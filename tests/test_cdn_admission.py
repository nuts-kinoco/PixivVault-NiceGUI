from collections import Counter

from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient, PublicImageReadClient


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
        reader.get_image_bytes(IMAGE)
        reader._get("home", "https://www.pixiv.net/", deadline=10**12)
        reader.get_image_bytes(IMAGE)
        reader._get("home", "https://www.pixiv.net/", deadline=10**12)

    public = PublicImageReadClient(transport=transport)
    try:
        public.set_request_admission(admissions.append)
        public.get_image_bytes(IMAGE)
    finally:
        public.close()

    assert Counter(request.full_url for request in requests) == {
        IMAGE: 3, "https://www.pixiv.net/": 2,
    }
    assert all(not request.has_header("Cookie") for request in requests if request.full_url == IMAGE)
    assert len(admissions) == 2
