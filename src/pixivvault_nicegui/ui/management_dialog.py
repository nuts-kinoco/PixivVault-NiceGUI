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


def focus_region(surface, return_focus=None, *, return_focus_key=None):
    """Identify a disappearing region and, when known, its explicit opener."""
    install_focus_recovery(surface.client)
    surface.props['data-pv-focus-region'] = 'true'
    if return_focus is not None:
        surface.props['data-pv-focus-origin'] = return_focus.html_id
        if return_focus_key is None:
            props = getattr(return_focus, 'props', None)
            if isinstance(props, dict) and props.get('data-pv-focus-key'):
                return_focus_key = props['data-pv-focus-key']
    if return_focus_key is not None:
        surface.props['data-pv-focus-origin-key'] = return_focus_key


def bind_dialog_keys(dialog, *, cancel=None, return_focus=None, focus_after_update=False):
    """Keep the real QDialog's Tab order contained and retain its opener."""
    focus_region(dialog, return_focus)
    element_id = json.dumps(dialog.html_id)
    explicit_id = json.dumps(return_focus.html_id) if return_focus is not None else 'null'
    if return_focus is not None or focus_after_update:
        dialog.props('no-refocus')
    if focus_after_update:
        dialog.props['data-pv-focus-after-update'] = 'true'
    dialog.on('before-show', js_handler=f'''() => {{
        document.activeElement?.closest('button, [role="switch"]')?.focus({{preventScroll:true}});
        window.pvFocus.captureDialogOrigin({element_id}, {{explicitId: {explicit_id}}});
        window.pvFocus.focusOnOpen(
            () => document.getElementById({element_id})?.querySelector('.q-dialog__inner'),
            {{dialogId: {element_id}}}
        );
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
    # Quasar removes the portal DOM before emitting hide. Restore through the
    # shared dialog-origin registry so implicit, explicit, and recreated openers survive.
    if not focus_after_update:
        dialog.on('hide', js_handler=f'''() => {{
            const closing = document.getElementById({element_id});
            const atViewport = window.pvFocus.viewportVersion();
            window.pvFocus.restoreAfterDialog({{
                dialogId: {element_id},
                explicitOriginId: {explicit_id},
                excluded: closing,
                atViewport,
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
    # The portal can disappear before its hide callback runs. Give the
    # mutation observer the same opener, so it won't focus a page heading first.
    focus_region(menu)
    menu_id = json.dumps(menu.html_id)
    menu.props('no-refocus')
    menu.on('before-show', js_handler=f'''() => {{
        const active = document.activeElement;
        const origin = active?.closest('button, [role="switch"]') ?? active;
        if (origin instanceof HTMLElement) origin.focus({{preventScroll:true}});
        window.pvMenuOrigin = origin instanceof HTMLElement
            ? {{id: {menu_id}, ref: new WeakRef(origin), key: origin.dataset?.pvFocusKey || null}}
            : null;
        window.pvFocus.focusOnOpen(() => {{
            const surface = document.getElementById({menu_id});
            if (surface && origin instanceof HTMLElement && !surface.contains(origin)) {{
                surface.pvFocusOrigin = origin;
            }}
            return surface;
        }}, {{trackDialogOrigin: false}});
    }}''')
    menu.on('hide', js_handler=f'''() => {{
        const closing = document.getElementById({menu_id});
        const session = window.pvMenuOrigin;
        const raw = session?.id === {menu_id} ? session.ref.deref() : null;
        const key = session?.id === {menu_id} ? session.key : null;
        if (session?.id === {menu_id}) window.pvMenuOrigin = null;
        const atViewport = window.pvFocus.viewportVersion();
        requestAnimationFrame(() => {{
            const origin = window.pvFocus.valid(raw) ? raw : window.pvFocus.resolveByKey(key);
            window.pvFocus.restore({{origin, excluded: closing, retiring: true, atViewport}});
        }});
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
        const restore = () => {{
            const rect = surface?.pvPreserveOriginScroll ? origin?.getBoundingClientRect() : null;
            if (surface?.pvPreserveOriginScroll && window.pvFocus.valid(origin) && rect &&
                rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth) {{
                origin.focus({{preventScroll:true}});
                if (document.activeElement === origin) return;
            }}
            window.pvFocus.restore({{origin, excluded: surface, near, retiring: true,
                alternatives: fallback ? [document.querySelector(fallback)] : [], fallbackFor: surface, atViewport}});
        }};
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


def remember_focus(surface, *, origin_viewer=None):
    if surface.client.has_socket_connection:
        surface.client.run_javascript(f'''(() => {{
            const viewer = document.getElementById({json.dumps(getattr(origin_viewer, 'html_id', None))});
            const origin = viewer?.pvAuthorOrigin ?? document.activeElement;
            const preserveScroll = !!viewer?.pvAuthorOrigin;
            if (viewer) viewer.pvAuthorOrigin = null;
            requestAnimationFrame(() => {{
                const surface = document.getElementById({json.dumps(surface.html_id)});
                if (surface && !surface.contains(origin)) {{
                    surface.pvFocusOrigin = origin;
                    surface.pvPreserveOriginScroll = preserveScroll;
                }}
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


def focus_after_dialog(client, *selectors, dialog=None):
    if core.loop is None:
        return
    install_focus_recovery(client)
    dialog_id = dialog if isinstance(dialog, str) else getattr(dialog, 'html_id', None)
    clean_selectors = [selector for selector in selectors if selector]
    client.run_javascript(f'''(() => {{
        const atViewport = window.pvFocus.viewportVersion();
        window.pvFocus.restoreAfterDialog({{
            dialogId: {json.dumps(dialog_id)},
            selectors: {json.dumps(clean_selectors)},
            atViewport,
        }});
    }})()''')
