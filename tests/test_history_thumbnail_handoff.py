"""History refreshes hand list thumbnail URLs over before the old pin closes."""
from types import SimpleNamespace

from pixivvault_nicegui.library_media_registry import PinnedLibraryImages
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView


class Pin(PinnedLibraryImages):
    def __init__(self, name, calls):
        self.name, self.calls = name, calls

    def reuse_list_thumbnails(self, previous=None):
        self.calls.append(('reuse', self.name, previous and previous.name))

    def close(self):
        self.calls.append(('close', self.name))

    def url(self, work_id, page, variant):
        return f'/{self.name}/{work_id}'


def test_new_pin_takes_over_before_the_old_pin_closes():
    calls, names = [], iter(('first', 'second'))
    services = SimpleNamespace(images=None, acquire_history_thumbnails=lambda _rows: Pin(next(names), calls))
    view = ViewHistoryView.__new__(ViewHistoryView)
    view.parent = SimpleNamespace(services=services)
    view._thumb_pin, view._thumb_rows = None, ()
    row = lambda wid: dict(work_id=wid, title='', author_name='', author_id='9',
                           thumbnail_url=f'https://i.pximg.net/c/250x250/img/{wid}_p0.jpg')
    view._thumbnail_sources([row('1')])
    view._thumbnail_sources([row('1'), row('2')])
    assert calls == [('reuse', 'first', None), ('reuse', 'second', 'first'), ('close', 'first')]
