"""UC-0432: the follow-list clear action only clears filtered matches."""

from types import SimpleNamespace

import pytest

from pixivvault_nicegui.author_download import AuthorTarget
from pixivvault_nicegui.ui import managed_download_view as download


class Props(dict):
    def __call__(self, _flags):
        return self.owner


class Control:
    """Record the real render method's output without a server or browser."""

    def __init__(self, text="", **_kwargs):
        self.text = text
        self.props = Props()
        self.props.owner = self

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        pass

    def classes(self, _classes):
        return self

    def on(self, *_args, **_kwargs):
        return self

    def clear(self):
        pass

    def update(self):
        pass

    def set_enabled(self, enabled):
        self.enabled = enabled

    def set_text(self, text):
        self.text = text


def author(index, name=None, *, origin="follow", star=False):
    return AuthorTarget(str(9 * 10**19 + index), name or "match", origin, star)


@pytest.fixture
def view(monkeypatch):
    buttons = []

    def button(*args, **kwargs):
        control = Control(*args, **kwargs)
        buttons.append(control)
        return control

    monkeypatch.setattr(download, "ui", SimpleNamespace(
        row=Control, button=button, tooltip=Control, label=Control))
    view = download.ManagedDownloadView.__new__(download.ManagedDownloadView)
    view.active, view.closed, view.author_loading, view.busy = True, False, False, False
    view.epoch, view.author_revision, view.follow_render_generation = 1, 7, 10
    view.follow_query, view.follow_favorites_only = "", False
    view.follow_sort_key, view.follow_descending, view.follow_shown = "follow_order", False, 48
    view.follow_authors = view.author_targets = ()
    view._author_records = {}
    view._owner = object()
    view.retains, view.chip_batches, view.buttons = [], [], buttons

    def retain(owner, ids):
        assert owner is view._owner
        view.retains.append(ids)

    # The sole permitted service call; any admission/scheduler/request attempt fails.
    view.services = SimpleNamespace(retain_managed_download_authors=retain)
    view._render_author_targets = lambda: view.chip_batches.append(view.author_targets)
    view._render_author_differences = view._render_remote_absent = lambda: None
    for name in ("author_status_label", "follow_star_filter", "follow_star_add_button",
                 "follow_direction", "follow_sort", "follow_all_button",
                 "follow_clear_button", "follow_counter", "follow_list"):
        setattr(view, name, Control())
    return view


def test_search_clear_handles_all_pages_and_preserves_other_targets_and_marks(view):
    first, *middle, last = (author(index) for index in range(1, 51))
    retain_follow = author(51, "other")
    retain_manual = author(52, "direct", origin="id")
    # Selection provenance is not used as a filter: a manually selected ID
    # that also appears in the filtered follow results should be removed.
    last_selected = author(50, "match (manual)", origin="id")
    view.follow_authors = (first, *middle, last, retain_follow)
    view.follow_query = "match"
    view.author_targets = (retain_manual, first, retain_follow, last_selected)

    assert view._clear_follow_selection()
    assert view.author_targets == (retain_manual, retain_follow)
    assert view.chip_batches == [(retain_manual, retain_follow)]
    assert view.retains == [frozenset((retain_manual.user_id, retain_follow.user_id))]
    assert view.author_revision == 8
    assert view.follow_render_generation == 11
    assert "48 / 50" in view.follow_counter.text and "選択 2 件" in view.follow_counter.text
    assert view.author_status_label.text == "作者 2 件の選択を解除しました（選択 2 件）"
    assert [item.text for item in view.buttons if first.user_id in item.text] == [
        f"{first.display_name} · {first.user_id}"]

    # Re-render without the filter: the retained row's mark comes from the real
    # selection state, not the prior DOM or a second list of checked values.
    view.buttons.clear()
    view.follow_query = "other"
    view._render_follow_list()
    assert [item.text for item in view.buttons if retain_follow.user_id in item.text] == [
        f"{retain_follow.display_name} · {retain_follow.user_id} ✓"]


@pytest.mark.parametrize("query,selected_in_results", [("nothing", True), ("match", False)])
def test_clear_with_no_selected_matching_author_does_not_mutate_or_repaint(
        view, query, selected_in_results):
    listed = author(1)
    other = author(2, "other", origin="id")
    view.follow_authors = (listed,)
    view.follow_query = query
    view.author_targets = (listed, other) if selected_in_results else (other,)
    original = view.author_targets

    assert view._clear_follow_selection()
    assert view.author_targets is original
    assert view.author_revision == 7 and view.follow_render_generation == 10
    assert view.author_status_label.text == ""
    assert not (view.retains or view.chip_batches or view.buttons)


@pytest.mark.parametrize("query", ["", "match"])
def test_star_filter_and_optional_name_filter_apply_together(view, query):
    star = author(1, "match", star=True)
    unstarred = author(2, "match")
    star_outside_name = author(3, "other", star=True)
    direct = author(4, "direct", origin="id")
    view.follow_authors = (star, unstarred, star_outside_name)
    view.author_targets = (star, unstarred, direct, star_outside_name)
    view.follow_query, view.follow_favorites_only = query, True

    assert view._clear_follow_selection()
    kept = (unstarred, direct, star_outside_name) if query else (unstarred, direct)
    assert view.author_targets == kept
    assert view.retains == [frozenset(a.user_id for a in kept)]
    assert view.chip_batches == [kept]


def test_clear_without_filter_preserves_author_absent_from_following(view):
    listed, direct = author(1), author(2, "direct", origin="id")
    view.follow_authors = (listed,)
    view.author_targets = (direct, listed)

    assert view._clear_follow_selection()
    assert view.author_targets == (direct,)
    assert view.chip_batches == [(direct,)]
    assert view.retains == [frozenset((direct.user_id,))]


def test_clear_still_empties_selection_if_every_selected_author_matches(view):
    view.follow_authors = view.author_targets = (author(1), author(2))

    assert view._clear_follow_selection()
    assert view.author_targets == ()
    assert view.chip_batches == [()]
    assert view.retains == [frozenset()]


@pytest.mark.parametrize(("flag", "value"), [
    ("busy", True), ("author_loading", True), ("closed", True), ("active", False)])
def test_disabled_clear_action_keeps_state(view, flag, value):
    view.follow_authors = view.author_targets = (author(1),)
    setattr(view, flag, value)

    assert not view._clear_follow_selection()
    assert view.author_targets == view.follow_authors
    assert view.author_revision == 7 and view.follow_render_generation == 10
    assert not (view.retains or view.chip_batches or view.buttons)
