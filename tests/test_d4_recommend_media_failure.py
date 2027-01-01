from nicegui import Client, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import recommend_view


def test_failed_new_media_snapshot_retires_all_old_shelves(monkeypatch):
    class OldMedia:
        closed = False

        def matches(self, _works):
            return False

        def close(self):
            self.closed = True

    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_recommend_media_failure'))
    try:
        with client:
            view = recommend_view.RecommendView(services)
            try:
                view.active = True
                view.data = dict(order=('trend', 'superlike'), writable=True, can_acquire=False,
                                 sections={}, trends=({'tag': 'x'},), added_tags=(), boosted=())
                old = OldMedia()
                view._media = old
                with view.body:
                    old_trend = ui.column()
                    old_superlike = ui.column()
                view._shelf_boxes = {'trend': old_trend, 'superlike': old_superlike}
                view._shelf_media = {'trend': old, 'superlike': old}
                monkeypatch.setattr(view, '_render_management_count', lambda: None)
                monkeypatch.setattr(view, '_visible_groups', lambda _: ())
                monkeypatch.setattr(view, '_visual_binding', lambda: None)
                monkeypatch.setattr(view, '_prefetch_shelves', lambda _: None)
                monkeypatch.setattr(view, '_render_shelf', lambda *_: None)

                def unavailable(*_args, **_kwargs):
                    raise RuntimeError('catalog unavailable')

                monkeypatch.setattr(recommend_view, 'RecommendationMediaSnapshot', unavailable)
                view.render(preserve_viewer=True, shelves=('trend',))
                assert old_trend.is_deleted and old_superlike.is_deleted
                assert old.closed
            finally:
                view.close()
    finally:
        client.delete()
