from collections import Counter

import pytest

from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient, PublicImageReadClient
from pixivvault_nicegui.request_policy import RequestAdmission, request_scope


IMAGE = "https://i.pximg.net/generated/fictional.png"


def test_cdn_does_not_consume_api_admission(tmp_path):
    admissions = []
    requests = []

    def transport(request, *_args):
        requests.append(request)
        return b"fake response"

    path = tmp_path / "generated.txt"
    path.write_text("# Netscape HTTP Cookie File\nwww.pixiv.net\tFALSE\t/\tTRUE\t\tgenerated\tfixture\n", encoding="ascii")
    with LivePixivReadClient(path, transport=transport) as reader:
        reader.set_request_admission(admissions.append)
        reader.get_display_image_bytes(IMAGE)
        reader._get("home", "https://www.pixiv.net/", deadline=10**12)
        reader.get_display_image_bytes(IMAGE)
        reader._get("home", "https://www.pixiv.net/", deadline=10**12)

    public = PublicImageReadClient(transport=transport)
    try:
        public.set_request_admission(admissions.append)
        public.get_display_image_bytes(IMAGE)
    finally:
        public.close()

    assert Counter(request.full_url for request in requests) == {
        IMAGE: 3, "https://www.pixiv.net/": 2,
    }
    assert all(not request.has_header("Cookie") for request in requests if request.full_url == IMAGE)
    assert len(admissions) == 2


def test_each_saved_image_waits_before_serial_transport(tmp_path):
    from time import monotonic

    start = monotonic()
    elapsed = 0.0
    sent = []
    bounds = []

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    def jitter(low, high):
        bounds.append((low, high))
        return (low + high) / 2

    def serial(request, *_args):
        sent.append(('serial', elapsed))
        return b'image'

    def display(request, *_args):
        sent.append(('display', elapsed))
        return b'image'

    serial.cdn = display
    path = tmp_path / 'generated.txt'
    path.write_text('# Netscape HTTP Cookie File\nwww.pixiv.net\tFALSE\t/\tTRUE\t\tgenerated\tfixture\n',
                    encoding='ascii')
    with LivePixivReadClient(path, transport=serial) as reader:
        reader.set_request_admission(RequestAdmission(
            lambda: 0.6, clock=lambda: start + elapsed, sleep=sleep, jitter=jitter))
        reader.get_image_bytes(IMAGE)
        reader.get_display_image_bytes(IMAGE)
        reader.get_image_bytes(IMAGE)

    assert bounds == [(0.48, 0.72)] * 2
    assert [lane for lane, _ in sent] == ['serial', 'display', 'serial']
    assert [round(t, 6) for _, t in sent] == [0.6, 0.6, 1.2]


def test_saved_image_wait_observes_cancel_before_transport(tmp_path):
    from time import monotonic

    now = monotonic()
    waits = []

    class Cancelled(Exception):
        pass

    def checkpoint():
        if waits:
            raise Cancelled()

    path = tmp_path / 'generated.txt'
    path.write_text('# Netscape HTTP Cookie File\nwww.pixiv.net\tFALSE\t/\tTRUE\t\tgenerated\tfixture\n',
                    encoding='ascii')
    with LivePixivReadClient(path, transport=lambda *_: pytest.fail('sent after cancel')) as reader:
        reader.set_request_admission(RequestAdmission(
            lambda: 1.5, clock=lambda: now, sleep=waits.append, jitter=lambda low, high: low))
        with request_scope(checkpoint=checkpoint), pytest.raises(Cancelled):
            reader.get_image_bytes(IMAGE)
    assert waits == [0.1]
