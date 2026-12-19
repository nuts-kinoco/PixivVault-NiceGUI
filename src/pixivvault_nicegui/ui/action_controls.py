"""Shared action hierarchy and compact dialog controls."""

from contextlib import contextmanager
from html import escape

from nicegui import ui
from nicegui.elements.dialog import Dialog
from nicegui.events import handle_event

from .management_dialog import dismiss_focus_js, install_focus_recovery, remember_focus, toast_dismiss_action


def refresh_button(on_click, *, label: str, testid: str):
    button = ui.button(icon='refresh', color=None, on_click=on_click).props('flat dense').classes('pv-hit28')
    button.props['aria-label'] = label
    button.props['data-testid'] = testid
    button.tooltip(label)
    return button


def retry_button(on_click=None, *, testid: str):
    return ui.button('再試行', icon='refresh', color=None, on_click=on_click).props(
        f'unelevated dense rounded no-caps data-testid={testid}').classes('pv-retry-action pv-hit28')


def primary_button(label, on_click=None, *, icon=None, testid=None):
    button = ui.button(label, icon=icon, color=None, on_click=on_click).props(
        'unelevated dense no-caps').classes('pv-btn-primary pv-hit28')
    if testid is not None:
        button.props['data-testid'] = testid
    return button


def secondary_button(label, on_click=None, *, icon=None, testid=None, outline=False):
    button = ui.button(label, icon=icon, color=None, on_click=on_click).props(
        ('outline' if outline else 'flat') + ' dense no-caps').classes('pv-btn-secondary pv-hit28')
    if testid is not None:
        button.props['data-testid'] = testid
    return button


def danger_button(label, on_click=None, *, icon=None, testid=None):
    """Style an action whose workflow already supplies its own confirmation."""
    button = ui.button(label, icon=icon, color=None, on_click=on_click).props(
        'unelevated dense no-caps').classes('pv-btn-danger pv-hit28')
    if testid is not None:
        button.props['data-testid'] = testid
    return button


def control_tooltip(control, label, *, set_aria_label=None):
    """Show the same tooltip on keyboard focus and mouse hover."""
    with control:
        tooltip = ui.tooltip(label).classes('pv-control-tooltip')
    if set_aria_label is None:
        set_aria_label = bool(control.props.get('icon')) and not any(
            control.props.get(name) for name in ('label', 'aria-label', 'aria-labelledby'))
    if set_aria_label:
        control.props['aria-label'] = label
    control.on('focus', js_handler=f'''event => {{
        if (event.target.matches(':focus-visible') && !document.querySelector('.q-menu')) {{
            getElement({tooltip.id})?.show?.();
        }}
    }}''')
    control.on('blur', js_handler=f'() => getElement({tooltip.id})?.hide?.()')
    control.on('keydown.escape', js_handler=f'''event => {{
        if (!getHtmlElement({tooltip.id})?.checkVisibility({{visibilityProperty: true}})) return;
        event.stopPropagation();
        getElement({tooltip.id})?.hide?.();
    }}''')
    return tooltip


_NOTICE_ROLES = {False: 'status', True: 'alert'}


def notice_role(*, important=False):
    return _NOTICE_ROLES[bool(important)]


def notify_action(message, *, type='info', important=False, within_dialog=None,
                  return_focus=None, on_dismiss=None, replaceable=False, timeout=None, close_button=False):
    """Show an action result. A global timeout, when supplied, is in seconds."""
    important = important or type == 'negative'
    if within_dialog is not None:
        return _dialog_notice(within_dialog, message, type, important, return_focus, on_dismiss)
    if timeout is None:
        timeout = 0 if important else 5
    options = {
        'classes': f'pv-toast pv-toast-{type}', 'attrs': {'role': notice_role(important=important)},
        'message': str(message), 'type': type, 'position': 'bottom', 'group': False,
        'timeout': timeout * 1000, 'multiLine': False, 'spinner': False, 'closeBtn': False,
    }
    if type in ('negative', 'positive', 'info'):
        # Leave the background to theme.py instead of Quasar's type color utility.
        options['color'] = f'pv-toast-{type}'
    client = ui.context.client
    if important or close_button:
        install_focus_recovery(client)
        options['actions'] = [
            {'label': '閉じる', 'class': 'pv-hit28', ':handler': toast_dismiss_action(return_focus)}
        ]

    if not hasattr(client, '_pv_action_notices'):
        client._pv_action_notices = {}
    notices = client._pv_action_notices
    for previous, (kind, can_replace) in list(notices.items()):
        if previous.is_deleted:
            notices.pop(previous)
        elif can_replace and kind == type:
            notices.pop(previous)
            previous.dismiss()
    while len(notices) >= 2:
        previous = next((notice for notice, (_, can_replace) in notices.items() if can_replace), None)
        if previous is None:
            # Keep unread important notices even when they fill the normal stack.
            break
        notices.pop(previous)
        previous.dismiss()

    def forget_notice(event):
        notices.pop(event.sender, None)
        if on_dismiss is not None:
            handle_event(on_dismiss, event)

    notification = ui.notification(options=options, on_dismiss=forget_notice)
    notices[notification] = (type, not important or replaceable)
    if important or replaceable or close_button or on_dismiss is not None:
        return notification


def _dialog_notice(content, message, kind, important, return_focus, on_dismiss):
    owner = content
    while not isinstance(owner, Dialog) and owner.parent_slot is not None:
        owner = owner.parent_slot.parent
    if not isinstance(owner, Dialog):
        owner = content

    if not hasattr(owner, '_pv_notices'):
        owner._pv_notices = {}

    notices = owner._pv_notices
    previous = notices.get(kind)
    if previous is not None and not previous.is_deleted:
        previous.delete()

    def dismiss(_event=None):
        if notices.get(kind) is alert:
            notices.pop(kind)
            alert.delete()
            if on_dismiss is not None:
                on_dismiss()

    with content, ui.row().classes(f'pv-dialog-alert pv-toast pv-toast-{kind}') as alert:
        message_label = ui.label(str(message)).classes('pv-dialog-alert-message')
        message_label.props['role'] = notice_role(important=important)
        close = secondary_button('閉じる')
    notices[kind] = alert

    close.on('click', dismiss, js_handler=dismiss_focus_js(alert, return_focus=return_focus))
    if return_focus is None:
        remember_focus(alert)
    return alert, message_label, close


def status_label(text='', *, testid=None, classes='pv-empty'):
    """Render a status or empty state and collapse its layout when the text is empty."""
    label = ui.label(text).classes(f'pv-hide-empty {classes}')
    label.props['role'] = notice_role()
    if testid is not None:
        label.props['data-testid'] = testid
    return label


@contextmanager
def dialog_card(title=None, *, subtitle=None, size='md', testid=None, classes=''):
    with ui.card().classes(f'pv-dialog-card pv-dialog-{size} {classes}') as card:
        if testid is not None:
            card.props['data-testid'] = testid
        if title is not None:
            ui.label(title).classes('pv-dialog-title')
        if subtitle:
            ui.label(subtitle).classes('pv-subtitle')
        yield card


def dialog_actions():
    return ui.row().classes('pv-dialog-actions')


class PageNavigation:
    """Keep the same navigation controls while the page or count changes."""

    def __init__(self, on_change, *, hide_single, testid, previous_testid, label_testid, next_testid):
        self.hide_single = hide_single
        self.page = 1
        self.page_count = 0
        with ui.row().classes('pv-page-navigation') as self.row:
            if testid is not None:
                self.row.props['data-testid'] = testid
            self.previous = secondary_button(
                '', None if on_change is None else lambda: on_change(self.page - 1), icon='chevron_left')
            self.previous.props['aria-label'] = '前のページ'
            self.label = ui.label().props('role=status')
            self.next = secondary_button(
                '', None if on_change is None else lambda: on_change(self.page + 1), icon='chevron_right')
            self.next.props['aria-label'] = '次のページ'
        for element, custom_testid, suffix in (
            (self.previous, previous_testid, 'previous'),
            (self.label, label_testid, 'label'),
            (self.next, next_testid, 'next'),
        ):
            if custom_testid is not None:
                element.props['data-testid'] = custom_testid
            elif testid is not None:
                element.props['data-testid'] = f'{testid}-{suffix}'

    def update(self, page, page_count):
        self.page_count = max(0, page_count)
        self.page = max(1, min(page, self.page_count))
        self.label.set_text(f'{self.page} / {self.page_count}' if self.page_count else '')
        self.previous.set_enabled(self.page > 1)
        self.next.set_enabled(self.page < self.page_count)
        self.row.set_visibility(self.page_count > int(self.hide_single))


def page_navigation(page, page_count, on_change, *, hide_single=False, testid=None,
                    previous_testid=None, label_testid=None, next_testid=None, return_handle=False):
    """Render one-based navigation for the caller's current page."""
    if not return_handle and page_count <= int(hide_single):
        return None
    navigation = PageNavigation(on_change, hide_single=hide_single, testid=testid,
                                previous_testid=previous_testid, label_testid=label_testid, next_testid=next_testid)
    navigation.update(page, page_count)
    return navigation if return_handle else navigation.row


def outlined_input(*args, **kwargs):
    return ui.input(*args, **kwargs).props('outlined dense')


def label_compact_select(control, label: str):
    # On the non-editable QSelect, aria-label attrs go on the wrapper, not
    # the focusable combobox. Use QSelect's for prop and a native label,
    # with no floating label, layout change, or client event listener.
    target = f'{control.html_id}-combobox'
    control.props['for'] = target
    relation = ui.html(escape(label), tag='label').style(
        'position:absolute;width:1px;height:1px;padding:0;margin:-1px;'
        'overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0;pointer-events:none')
    relation.props['for'] = target


def outlined_select(*args, **kwargs):
    return ui.select(*args, **kwargs).props('outlined dense')
