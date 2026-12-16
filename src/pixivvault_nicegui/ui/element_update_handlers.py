"""Reuse the three fixed property-change signatures in the pinned NiceGUI renderer."""
from functools import wraps
from types import FunctionType, MethodType

import nicegui
from nicegui import helpers
from nicegui.classes import Classes
from nicegui.props import Props
from nicegui.style import Style


def reuse_update_signatures() -> None:
    inspect_handler = helpers.expects_arguments
    if nicegui.__version__ != '3.18.0' or getattr(inspect_handler, '_pv_update_signatures', False):
        return

    # A function's binding removes its first parameter regardless of which
    # element owns the collection. Never keep a client or bound method here.
    signatures = {kind._update: inspect_handler(MethodType(kind._update, object()))
                  for kind in (Classes, Props, Style)}

    @wraps(inspect_handler)
    def expects_arguments(handler):
        if isinstance(handler, MethodType) and isinstance(handler.__func__, FunctionType):
            if handler.__func__ in signatures:
                return signatures[handler.__func__]
        return inspect_handler(handler)

    expects_arguments._pv_update_signatures = True
    helpers.expects_arguments = expects_arguments
