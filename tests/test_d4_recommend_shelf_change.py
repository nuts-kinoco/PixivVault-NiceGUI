from types import SimpleNamespace
import pytest

from pixivvault_nicegui.ui.recommend_view import RecommendView


@pytest.mark.parametrize('populate', [True, False])
def test_changing_one_shelf_does_not_rebuild_other_shelves(populate):
    # Anonymous slots carry no artwork, image, or external identity.
    empty = SimpleNamespace(works=())
    populated = SimpleNamespace(works=(object(),))
    before, after = (empty, populated) if populate else (populated, empty)
    base = dict(order=('certain', 'superlike'), writable=True, can_acquire=True,
                hidden_works=(), hidden_authors=(), collapsed=(), unavailable=(), errors={},
                sections={'certain': (populated,), 'superlike': (before,)})
    updated = dict(base, sections={'certain': base['sections']['certain'], 'superlike': (after,)})
    view = RecommendView.__new__(RecommendView)
    view.data = base
    view._media = SimpleNamespace(projection_source_current=lambda: True)
    view.closed = False
    view.active = True
    view.epoch = 1
    view._acquisition_refusal = None
    view._visual_display = None
    view._visual_binding = lambda: None
    view._sync_undo = lambda *_: None
    renders = []
    view.render = lambda **kw: renders.append(kw)

    assert view._publish(updated, 1, None)
    assert renders == [dict(preserve_viewer=False, shelves=('superlike',))]
