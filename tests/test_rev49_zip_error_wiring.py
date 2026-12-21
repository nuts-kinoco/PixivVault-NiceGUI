"""Error-boundary tests only; no work data or archive fixtures."""
from zipfile import BadZipFile
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import legacy_zip_export as export
from pixivvault_nicegui.job_failure import job_failure_code, job_failure_text
from pixivvault_nicegui.services import ApplicationServices


def test_normal_export_rejects_existing_corrupt_real_zip():
    """PV_CORRUPT_ZIP_COPY must point to a damaged independent real ZIP copy."""
    name = os.environ.get('PV_CORRUPT_ZIP_COPY')
    if not name:
        pytest.skip('independent damaged real ZIP copy not supplied')
    path = Path(name)
    storage = SimpleNamespace(convert=lambda **kw: None, owned_archive=lambda _: path)
    service = SimpleNamespace(legacy_zip_export_available=True,
                              managed_downloads=SimpleNamespace(author_storage=storage))
    with pytest.raises(export.LegacyZipCorruptError):
        asyncio.run(ApplicationServices.export_managed_author_zip(service, '1'))


def test_bad_zip_file_is_reported_as_corrupt(monkeypatch, caplog):
    def reject(*args, **kwargs):
        raise BadZipFile('private-marker')
    monkeypatch.setattr(export, 'ZipFile', reject)
    with pytest.raises(export.LegacyZipCorruptError) as caught:
        export._verify_previous_zip(None)
    assert job_failure_code(caught.value) == 'legacy_zip_corrupt'
    assert caught.value.exception_type == 'BadZipFile'
    assert 'BadZipFile' in caplog.text and 'private-marker' not in caplog.text
    assert 'private-marker' not in str(caught.value)


def test_replace_oserror_is_reported_without_private_details(monkeypatch, caplog):
    def reject(*args):
        raise OSError('private-marker')
    monkeypatch.setattr(export.os, 'replace', reject)
    with pytest.raises(export.LegacyZipReplaceError) as caught:
        export._replace_previous_zip(None, None)
    assert job_failure_code(caught.value) == 'legacy_zip_replace_failed'
    assert caught.value.exception_type == 'OSError'
    assert 'OSError' in caplog.text and 'private-marker' not in caplog.text
    assert 'private-marker' not in str(caught.value)


def test_other_io_errors_do_not_claim_replacement_failure(monkeypatch):
    def reject(*args, **kwargs):
        raise OSError('private-marker')
    monkeypatch.setattr(export, 'ZipFile', reject)
    with pytest.raises(OSError):
        export._verify_previous_zip(None)


def test_fixed_notices_are_distinct_and_do_not_include_error_text():
    corrupt = job_failure_text('legacy_zip_corrupt')
    replacement = job_failure_text('legacy_zip_replace_failed')
    assert '破損' in corrupt and '置き換え' in replacement
    assert corrupt != replacement and 'private-marker' not in corrupt + replacement
