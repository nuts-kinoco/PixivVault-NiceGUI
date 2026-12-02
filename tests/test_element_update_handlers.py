from functools import partial
from types import MethodType

from nicegui import helpers
from nicegui.classes import Classes
from nicegui.props import Props
from nicegui.style import Style


def test_only_known_bound_update_signatures_are_reused(monkeypatch):
    from pixivvault_nicegui.ui.element_update_handlers import reuse_update_signatures

    original = helpers.expects_arguments
    calls = []

    def counted(handler):
        calls.append(handler)
        return original(handler)

    monkeypatch.setattr(helpers, 'expects_arguments', counted)
    reuse_update_signatures()
    installed = helpers.expects_arguments
    reuse_update_signatures()
    assert helpers.expects_arguments is installed
    calls.clear()
    owner = object()
    for kind in (Props, Classes, Style):
        assert not installed(MethodType(kind._update, owner))
    assert not calls

    def required(arg):
        return arg

    for handler in (required, partial(required, 'value'), Props._update):
        assert installed(handler) == original(handler)
    assert len(calls) == 3
