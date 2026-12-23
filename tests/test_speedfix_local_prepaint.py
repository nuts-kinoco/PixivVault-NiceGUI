"""Local search/pre-paint controls only. No artwork, media, app server or database."""
import pytest
from nicegui import Client, ui

from pixivvault_nicegui import library_filters as lf
from pixivvault_nicegui.recommendation_state import ORDER
from pixivvault_nicegui.ui.recommend_view import RecommendView


@pytest.mark.parametrize('options', [{}, {'authors': frozenset({'42'})}, {'include_ai_tags': True}])
def test_search_without_tag_condition_does_not_normalize_input(monkeypatch, options):
    filters = lf.LibraryFilters(**options)
    monkeypatch.setattr(lf, '_normalize_tags', lambda xs: pytest.fail('unnecessary normalization'))
    assert filters.matches(('ＡＢＣ', 'タグ')) is True


@pytest.mark.parametrize('include,exclude,mode,tags,expected', [
    (('abc',), (), 'and', ('ＡＢＣ',), True),
    (('ABC', '効率'), (), 'and', ('ＡＢＣ',), False),
    (('ABC', '効率'), (), 'or', ('ＡＢＣ',), True),
    ((), ('abc',), 'and', ('ＡＢＣ',), False),
    (('xyz',), ('abc',), 'or', ('xyz', 'ＡＢＣ'), False),
    (('xyz',), (), 'or', (), False),
])
def test_active_tag_condition_keeps_normalized_semantics(include, exclude, mode, tags, expected):
    assert lf.LibraryFilters(frozenset(include), frozenset(exclude), mode).matches(tags) is expected


def test_non_dto_and_iterators_keep_their_original_validation_and_consumption():
    seen = []
    def tags():
        seen.append('started')
        yield 'Ａ'
    assert lf.LibraryFilters().matches(tags())
    assert seen == ['started']
    with pytest.raises(TypeError):
        lf.LibraryFilters().matches(None)


def test_first_draw_defers_only_hidden_controls_and_uses_latest_order():
    # Only labels/controls for five reorderable sections; no recommendation items.
    client = Client(ui.page('/_speedfix_order_only'))
    try:
        with client:
            v = RecommendView.__new__(RecommendView)
            v.settings_panel = ui.column()
            with v.settings_panel:
                v.order_rows = ui.column()
            v.settings_toggle = ui.button('settings')
            v.settings_panel.set_visibility(False)
            v.data = {'order': ORDER, 'writable': True, 'boosted': (('42', 'name'),)}
            v._order_controls_key = None
            v.busy = False
            v._render_order_controls(v.data, True)
            assert not list(v.order_rows.descendants())
            # Controls must represent the latest publication, not the initial one.
            v.data = dict(v.data, order=tuple(reversed(ORDER)), writable=False)
            v._toggle_settings()
            buttons = [b for b in v.order_rows.descendants() if isinstance(b, ui.button)]
            assert len(buttons) == 2 * len(ORDER) and all(not b.enabled for b in buttons)
            assert buttons[0].props['data-testid'] == f'recommend-order-{ORDER[-1]}-up'
            assert v.settings_toggle.props['aria-expanded'] == 'true'
            v._render_order_controls(v.data, True)
            assert buttons == [b for b in v.order_rows.descendants() if isinstance(b, ui.button)]
            v._render_order_controls(v.data, False)
            assert not list(v.order_rows.descendants())
            v._toggle_settings()
            v.data = dict(v.data, writable=True)
            v.busy = True
            # Ordinary lock/restore must also cover controls materialized mid-operation.
            v.body = ui.column()
            v._management_body = ui.column()
            v._busy_buttons = []
            v._toggle_settings()
            buttons = [b for b in v.order_rows.descendants() if isinstance(b, ui.button)]
            assert all(not b.enabled for b in buttons)
            assert len(v._busy_buttons) == len(buttons)
            for b, enabled in v._busy_buttons:
                b.set_enabled(enabled)
            assert [b.enabled for b in buttons] == [False, True] + [True] * 6 + [True, False]
    finally:
        client.delete()
