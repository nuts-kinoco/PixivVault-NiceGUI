"""Shared keyboard containment and focus recovery for application overlays."""
import json
from pathlib import Path

from nicegui import core, ui


_RECOVERY = Path(__file__).with_name('focus_recovery.js').read_text(encoding='utf-8')


def install_focus_recovery(client):
    if getattr(client, '_pv_focus_recovery', False):
        return
    client._pv_focus_recovery = True
    if client.has_socket_connection:
        client.run_javascript(_RECOVERY)
    else:
        with client:
            ui.add_head_html(f'<script>{_RECOVERY}</script>')


def focus_region(surface, return_focus=None):
    """Identify a disappearing region and, when known, its explicit opener."""
    install_focus_recovery(surface.client)
    surface.props['data-pv-focus-region'] = 'true'
    if return_focus is not None:
        surface.props['data-pv-focus-origin'] = return_focus.html_id


def bind_dialog_keys(dialog, *, cancel=None, return_focus=None, focus_after_update=False):
    """Keep the real QDialog's Tab order contained and retain its opener."""
    focus_region(dialog, return_focus)
    element_id = json.dumps(dialog.html_id)
    origin = f"document.getElementById({json.dumps(return_focus.html_id)})" if return_focus is not None else 'null'
    if return_focus is not None or focus_after_update:
        dialog.props('no-refocus')
    if focus_after_update:
        dialog.props['data-pv-focus-after-update'] = 'true'
    dialog.on('before-show', js_handler=f'''() => {{
        document.activeElement?.closest('button, [role="switch"]')?.focus({{preventScroll:true}});
        window.pvFocus.focusOnOpen(() => document.getElementById({element_id})?.querySelector('.q-dialog__inner'));
    }}''')
    dialog.on('keydown', js_handler=f'''event => {{
        if (event.key !== 'Tab' || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
        const scope = document.getElementById({element_id})?.querySelector('.q-dialog__inner');
        if (!scope || !scope.contains(event.target)) return;
        const stops = window.pvFocus.stops(scope).sort((a, b) => (a.tabIndex || Infinity) - (b.tabIndex || Infinity));
        const first = stops[0], last = stops.at(-1), active = document.activeElement;
        if (!stops.includes(active) || (event.shiftKey ? active === first : active === last)) {{
            event.preventDefault();
            (event.shiftKey ? last ?? scope : first ?? scope).focus();
        }}
    }}''')
    # Quasar handles the implicit opener. The shared recovery can supply
    # a fallback or use the explicit opener if focus is still unclaimed.
    if not focus_after_update:
        dialog.on('hide', js_handler=f'''() => {{
            const closing = document.getElementById({element_id});
            const atViewport = window.pvFocus.viewportVersion();
            requestAnimationFrame(() => {{
                window.pvFocus.restore({{origin: {origin} ?? window.pvFocus.originOf(closing),
                                        excluded: closing, atViewport}});
            }});
        }}''')
    if cancel is not None:
        dialog.on('keydown.escape.stop.prevent', cancel)
    return dialog


def managed_dialog(*, cancel=None, return_focus=None, focus_after_update=False):
    return bind_dialog_keys(ui.dialog(), cancel=cancel, return_focus=return_focus,
                            focus_after_update=focus_after_update)


def bind_menu_open_focus(menu):
    """Enter an application menu and return to its invoking control."""
    install_focus_recovery(menu.client)
    menu_id = json.dumps(menu.html_id)
    menu.props('no-refocus')
    menu.on('before-show', js_handler=f'''() => {{
        const active = document.activeElement;
        const origin = active?.closest('button, [role="switch"]') ?? active;
        if (origin instanceof HTMLElement) origin.focus({{preventScroll:true}});
        window.pvMenuOrigin = origin instanceof HTMLElement ? {{id: {menu_id}, ref: new WeakRef(origin)}} : null;
        window.pvFocus.focusOnOpen(() => document.getElementById({menu_id}));
    }}''')
    menu.on('hide', js_handler=f'''() => {{
        const closing = document.getElementById({menu_id});
        const session = window.pvMenuOrigin;
        const origin = session?.id === {menu_id} ? session.ref.deref() : null;
        if (session?.id === {menu_id}) window.pvMenuOrigin = null;
        const atViewport = window.pvFocus.viewportVersion();
        requestAnimationFrame(() => window.pvFocus.restore({{origin, excluded: closing, retiring: true, atViewport}}));
    }}''')
    return menu


def dismiss_focus_js(surface, *, return_focus=None, fallback=None, hide_immediately=False):
    """Use the same recovery order for explicit closes and DOM updates."""
    focus_region(surface, return_focus)
    return f'''() => {{
        const surface = document.getElementById({json.dumps(surface.html_id)});
        const near = surface?.parentElement?.closest('.q-dialog__inner,.pv-content,.pv-header,.pv-shell');
        const fallback = {json.dumps(fallback)};
        const origin = window.pvFocus.originOf(surface);
        const atViewport = window.pvFocus.viewportVersion();
        const restore = () => window.pvFocus.restore({{origin, excluded: surface, near, retiring: true,
            alternatives: fallback ? [document.querySelector(fallback)] : [], fallbackFor: surface, atViewport}});
        if ({str(hide_immediately).lower()} && surface && window.did_handshake && window.socket?.connected) {{
            surface.classList.add('hidden');
            requestAnimationFrame(() => {{
                if (surface.classList.contains('hidden')) restore();
            }});
        }} else {{
            restore();
        }}
        emit();
    }}'''


def remember_focus(surface):
    if surface.client.has_socket_connection:
        surface.client.run_javascript(f'''(() => {{
            const origin = document.activeElement;
            requestAnimationFrame(() => {{
                const surface = document.getElementById({json.dumps(surface.html_id)});
                if (surface && !surface.contains(origin)) surface.pvFocusOrigin = origin;
            }});
        }})()''')


def toast_dismiss_action(return_focus=None):
    target = (f'document.getElementById({json.dumps(return_focus.html_id)})'
              if return_focus is not None else 'document.activeElement')
    return f'''(() => {{
        const origin = {target};
        return () => {{
            const surface = document.activeElement?.closest('.q-notification');
            window.pvFocus.restore({{origin, excluded: surface, near: origin?.parentElement, retiring: true}});
        }};
    }})()'''


def focus_after_dialog(client, *selectors):
    if core.loop is None:
        return
    install_focus_recovery(client)
    client.run_javascript(f'''(() => {{
        const atViewport = window.pvFocus.viewportVersion();
        requestAnimationFrame(() => {{
            const alternatives = {json.dumps(selectors)}.flatMap(selector => [...document.querySelectorAll(selector)]);
            window.pvFocus.restore({{alternatives, atViewport}});
        }});
    }})()''')
