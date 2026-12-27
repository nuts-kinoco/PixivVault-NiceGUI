"""Shared summary and lazy details for the two automatic processes."""
from dataclasses import dataclass
import asyncio
import json
import sqlite3

from nicegui import ui

from .action_controls import control_tooltip, dialog_actions, notify_action, secondary_button
from .management_dialog import managed_dialog
from .metadata_view import MetadataView
from .network_stop_message import PROCESS_RATE_STOP_MESSAGE
from .scheduler_view import SchedulerView, format_next_due
from .shared_log_view import SharedLogView

PROCESSES = {'scheduler': '定期チェック', 'metadata': 'メタデータ補完'}


def _automation_log_entry(entry):
    # Existing shared records use fixed lead-ins from the scheduler and
    # metadata workers, including their acquisition-stop messages.
    return entry.message.startswith(('☆ お気に入り自動チェック', '定期チェックの', 'メタデータ自動処理'))


@dataclass(frozen=True)
class Summary:
    state: str = '状態を確認できません'
    last: str | None = None
    next: str | None = None
    failure: object = None
    stopped: bool = False
    running: bool = False

    def line(self, key):
        return (f'{PROCESSES[key]}：{self.state} ／ 最終実行 {self.last or "—"}'
                f' ／ 次回 {self.next or "—"}' + (' ／ 要確認' if self.failure else ' ／ 失敗なし'))


def summaries(services):
    from ..request_policy import is_rate_stop_notice, metadata_auto_rate_stopped
    policy = getattr(services, '_request_retry', None)
    rate_stopped = bool(getattr(policy, '_rate_stopped', False))
    records = tuple(policy.progress_snapshot()) if policy is not None else ()
    confirmed_stop = rate_stopped or any(
        record.get('stop_cause') == 'durable_gate' or
        (record.get('status') == 429 and is_rate_stop_notice(record))
        for record in records if record['phase'] == 'stopped')
    unknown_stop = any(record.get('stop_cause') == 'gate_unverified'
                       for record in records if record['phase'] == 'stopped')
    held = any(record.get('stop_cause') == 'verification_pending' for record in records)
    blocked = confirmed_stop or unknown_stop or held
    deferred = getattr(getattr(services, 'native_profile', None), 'automatic_requests_deferred', False)
    blocked_state = '通信保留中。設定で認証を確認' if held else '取得停止中' if confirmed_stop else '状態を確認できません'
    scheduler = services.managed_schedule_runner
    schedule = getattr(scheduler, 'display_state', None)
    ledger = services.managed_scheduler
    if schedule is not None and getattr(ledger, '_account_guard', False):
        owner = getattr(services, '_automation_scheduler_owner', None)
        initial = getattr(services, '_automation_initial_schedule', None)
        if initial is not None and initial[0] == schedule[0] and scheduler.display_failure is None:
            owner = initial[1]
        following = services.following_sync
        if (owner is None or owner.following is not following or owner.epoch != following._owner_epoch
                or owner.scope.reader is not services.live_client
                or getattr(services.live_client, '_closed', False)
                or owner.scope.epoch != getattr(services.live_client, '_auth_epoch', 0)
                or owner.account_id != getattr(services.live_client, '_verified_identity', None)):
            schedule = None
    if services.managed_scheduler is None:
        periodic = Summary('未起動' if services.managed_downloads is not None else
                           '認証前に設定できます' if getattr(services, 'profile_root', None) is not None
                           and getattr(services, 'preferences', None) is not None else '利用不可')
    elif deferred and not blocked:
        periodic = Summary('次回起動まで自動取得を休止')
    elif schedule is None or getattr(services, '_scheduler_waiting_for_auth', False):
        periodic = Summary('認証・フォロー情報の確認待ち')
    else:
        state, _ = schedule
        enabled = bool(state.interval_hours or state.startup_check)
        phase = scheduler.display_phase
        failure = scheduler.display_failure
        status = ('停止要求中（通信完了待ち）' if phase == 'stopping' else
                  '実行中' if phase == 'running' else '停止（設定 OFF）' if not enabled else
                  PROCESS_RATE_STOP_MESSAGE if rate_stopped else
                  blocked_state if blocked else '停止しました' if phase == 'stopped' else
                  '要確認' if failure else '予定待ち')
        next_display = (None if status == '停止（設定 OFF）' or not state.next_due_utc
                        else format_next_due(state.next_due_utc))
        last_display = format_next_due(state.last_due_utc) if state.last_due_utc else None
        periodic = Summary(status, last_display, next_display, failure,
                           blocked and enabled, phase in {'running', 'stopping'})
    if services.managed_downloads is None:
        metadata = Summary('認証前に設定できます' if getattr(services, 'profile_root', None) is not None
                           and getattr(services, 'preferences', None) is not None else '利用不可')
    else:
        enabled = getattr(services, '_metadata_auto_seen', None)
        running = services._metadata_run_lock.locked()
        cancelling = running and services._metadata_cancel_event.is_set()
        auto_rate_stopped = metadata_auto_rate_stopped()
        auto = getattr(services, '_metadata_auto', None)
        current = getattr(services, '_automation_metadata_result', None)
        reader = services.live_client
        owner = (reader, getattr(reader, '_verified_identity', None))
        _, stopped, failure, last = current if current and current[0] == owner else (None, None, None, None)
        if cancelling:
            state = '停止要求中（通信完了待ち）'
        elif running:
            state = '実行中'
        elif deferred and not blocked:
            state = '次回起動まで自動取得を休止'
        elif enabled is False:
            state = '停止（設定 OFF）'
        elif enabled is None:
            state = '状態を確認できません'
        elif auto_rate_stopped:
            state = '停止（アクセス制限・再起動まで）'
        elif blocked:
            state = PROCESS_RATE_STOP_MESSAGE if rate_stopped else blocked_state
        elif stopped == 'cancelled':
            state = '停止しました'
        else:
            state = '要確認' if failure else '予定待ち'
        next_display = None if deferred or enabled is False or auto_rate_stopped else getattr(auto, 'next_run_display', None)
        metadata = Summary(state, last, next_display, failure,
                           (blocked or auto_rate_stopped) and enabled is True, running)
    return {'scheduler': periodic, 'metadata': metadata}


class AutomationDialog:
    def __init__(self, shell, button, settings_button):
        self.shell = shell
        self.services = shell.services
        self.client = shell.client
        self.button, self.settings_button = button, settings_button
        self.views, self.panels, self.tabs = {}, {}, {}
        self.selected = 'scheduler'
        self.return_button = button
        self.acknowledged = {}
        self.current = {}
        self.preference_labels = {}
        self.dialog = None
        self.log = None
        self._completion = None
        self._notification_generation = 0
        with button:
            self.badge = ui.badge('').props('floating color=negative aria-hidden=true')
            self.badge.set_visibility(False)
        self.tooltip = control_tooltip(button, '自動処理')
        self.timer = ui.timer(1, self.tick, immediate=False)

    def build_status(self):
        with ui.element('div').classes('pv-automation-status'):
            self.unresolved = ui.label('').props('data-testid=automation-unresolved')
            self.breakdown = ui.label('').props('data-testid=automation-breakdown')
            self.live = ui.label('').props('role=status aria-atomic=true data-testid=automation-status')
        self.refresh_summary()

    def available(self, key):
        return self.shell._tab_available(key)

    def show_hint(self):
        store = self.services.preferences
        if store is None:
            return
        try:
            snapshot = store.snapshot()
            if snapshot.values['automation_nav_hint_seen'] == '1':
                return
            store.update({'automation_nav_hint_seen': '1'}, expected_revision=snapshot.revision)
        except Exception:
            return
        notify_action('定期チェックとメタデータ補完は「自動処理」に移りました',
                      timeout=6, close_button=True, return_focus=self.button)

    def refresh_summary(self):
        current = summaries(self.services)
        previous = self.current
        if current == previous:
            # The shared stop can change while the dialog is closed and both schedules are off.
            if self.dialog is not None:
                self.render_recovery_actions()
            return
        self.current = current
        events = []
        for key, item in current.items():
            old = previous.get(key)
            if old is None or item.failure != old.failure:
                self.acknowledged.pop(key, None)
                if item.failure:
                    events.append(f'{PROCESSES[key]}：未解消の失敗があります')
                elif old and old.failure:
                    events.append(f'{PROCESSES[key]}：未解消の表示を解除しました')
            if old and item.stopped != old.stopped:
                events.append(f'{PROCESSES[key]}：{item.state}')
        if events:
            self.live.set_text(' ／ '.join(events))
        self.render_summary()

    async def tick(self):
        if self.shell.closed:
            return
        self.refresh_summary()
        signal = getattr(self.services, '_automation_scheduler_completion', None)
        if signal is None or signal[0] == self._notification_generation or not self.client.has_socket_connection:
            return
        serial, ledger, owner = signal
        self._notification_generation = serial
        try:
            pending = await asyncio.to_thread(ledger.claim_pending_notifications, owner=owner)
            if not pending or self.shell.closed or self.services.managed_scheduler is not ledger:
                return
            if owner is not None:
                with owner.current():
                    self._notify_completion(len(pending))
            else:
                self._notify_completion(len(pending))
        except (RuntimeError, OSError, sqlite3.Error):
            return

    def _notify_completion(self, count):
        if self._completion is not None and not self._completion.is_deleted:
            self._completion.dismiss()
        with self.client:
            self._completion = notify_action(f'保存完了: {count}件', type='positive', replaceable=True)

    def render_summary(self):
        failures = sum(bool(item.failure) for item in self.current.values())
        stopped = any(item.stopped for item in self.current.values())
        checked = len(self.acknowledged)
        title = f'自動処理：未解消 {failures}' if failures else ''
        detail = f'未確認 {failures - checked}／確認済み {checked}' if failures else ''
        self.unresolved.set_text(title)
        self.breakdown.set_text(detail)
        self.badge.set_text('!' if failures else '■')
        self.badge.set_visibility(bool(failures or stopped))
        self.badge.props['color'] = 'negative' if failures else 'warning'
        name = '。'.join(filter(None, (title or '自動処理', detail, *(
            f'{PROCESSES[key]}：{item.state}' for key, item in self.current.items()))))
        self.button.props['aria-label'] = name
        self.tooltip.set_text(name)
        for key, item in self.current.items():
            if self.dialog is not None:
                self.labels[key].set_text(item.line(key))
                self.ack_buttons[key].set_visibility(bool(item.failure) and key not in self.acknowledged)
                self.confirmed[key].set_visibility(bool(item.failure) and key in self.acknowledged)
                if key == 'scheduler' and key in self.views:
                    self.views[key].update_automation_controls(item.state, item.running, next_display=item.next)
            label = self.preference_labels.get(key)
            if label is not None and not label.is_deleted:
                label.set_text(item.line(key))
        if self.dialog is not None:
            self.render_recovery_actions()

    def render_recovery_actions(self):
        shared = self.shell.get_recovery_view
        status = self.shell.request_status_view
        can_confirm = status is not None and status.confirm_button.visible and status.confirm_button.enabled
        available = shared.entry.enabled if shared is not None else can_confirm
        if shared is not None:
            reason = shared.busy_reason.text
        else:
            reason = 'この画面で再確認できる通信記録がありません。画面上部の停止の詳細を確認してください。'
        # The modal covers the shared header, even when both schedules are off.
        notice = status.stop_summary if status is not None else ''
        if shared is not None and shared.summary_reason.visible:
            notice = shared.summary_reason.text
            if available and not any(item.stopped for item in self.current.values()):
                notice += '画面上部の「取得停止の確認・回復」で状態を確認できます。'
        for key, button in self.recover_buttons.items():
            stopped = self.current[key].stopped
            button.set_visibility(stopped)
            button.set_enabled(available)
            message = notice + (reason if stopped and not available else '')
            self.recovery_reasons[key].set_text(message)
            self.recovery_reasons[key].set_visibility(bool(message))
            notice = ''  # Show the common notice once.

    def acknowledge(self, key):
        if self.current[key].failure:
            self.acknowledged[key] = self.current[key].failure
            self.render_summary()

    def open(self, key=None, *, from_settings=False):
        if self.shell.closed:
            return
        self.refresh_summary()
        choices = [candidate for candidate in PROCESSES if self.available(candidate)]
        if key is None:
            key = next((k for k in choices if self.current[k].failure), None) or next(
                (k for k in choices if self.current[k].running), None) or next(iter(choices), 'scheduler')
        elif key not in choices:
            notify_action(f'{PROCESSES[key]}はこの起動では利用できません。', type='warning')
            return
        if self.dialog is None:
            # Settings rebuilds its own content on each open. Keep the
            # automation dialog in the page slot, not the click sender's slot.
            with self.client:
                self.build()
        self.return_button = self.settings_button if from_settings else self.button
        self.dialog.props['data-pv-focus-origin'] = self.return_button.html_id
        self.button.props['aria-controls'] = self.dialog.html_id
        self.select(key)
        self.dialog.open()
        self.focus_tab()

    def build(self):
        self.labels, self.ack_buttons, self.confirmed, self.recover_buttons, self.recovery_reasons = {}, {}, {}, {}, {}
        self.dialog = managed_dialog().props('no-refocus data-testid=automation-dialog')
        with self.dialog, ui.card().classes('pv-automation-dialog'):
            with ui.row().classes('w-full items-center justify-between gap-1'):
                title = ui.label('自動処理').classes('pv-dialog-title').props('role=heading aria-level=2')
                self.dialog.props['aria-labelledby'] = title.html_id
                self.dialog.props['aria-modal'] = 'true'
            for key in PROCESSES:
                with ui.row().classes('w-full items-center gap-1'):
                    self.labels[key] = ui.label('').classes('pv-subtitle')
                    self.ack_buttons[key] = secondary_button('確認済みにする', lambda _, key=key: self.acknowledge(key),
                                                              testid=f'automation-ack-{key}')
                    self.confirmed[key] = ui.label('確認済み').classes('pv-subtitle')
                    self.recover_buttons[key] = secondary_button('取得停止の確認・回復', self.open_recovery,
                                                                 testid=f'automation-recover-{key}')
                    self.recovery_reasons[key] = ui.label().classes('pv-subtitle').props('role=status')
                    self.recover_buttons[key].props['aria-describedby'] = self.recovery_reasons[key].html_id
            with ui.row().classes('w-full gap-1').props('role=tablist aria-label=自動処理の詳細') as tablist:
                for key, label in PROCESSES.items():
                    self.tabs[key] = secondary_button(label, lambda _, key=key: self.select(key),
                                                      testid=f'automation-{key}').props('role=tab')
            tablist.on('keydown', js_handler="""event => {
                const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
                if (!keys.includes(event.key) || event.isComposing) return;
                const tabs = [...event.currentTarget.querySelectorAll('[role=tab]:not(:disabled)')];
                const index = tabs.indexOf(event.target.closest('[role=tab]'));
                if (index < 0 || !tabs.length) return;
                event.preventDefault();
                const target = {Home: 0, End: tabs.length - 1,
                    ArrowLeft: (index + tabs.length - 1) % tabs.length,
                    ArrowRight: (index + 1) % tabs.length}[event.key];
                tabs[target].click();
            }""")
            with ui.column().classes('pv-automation-scroll w-full'):
                for key in PROCESSES:
                    panel = self.panels[key] = ui.column().classes('w-full').props('role=tabpanel')
                    panel.props['aria-labelledby'] = self.tabs[key].html_id
                    self.tabs[key].props['aria-controls'] = panel.html_id
                    self.tabs[key].set_enabled(self.available(key))
                self.log = SharedLogView(self.services.shared_log, following=self.services.following_sync,
                                         entry_filter=_automation_log_entry)
                self.log.show_tab('download')
            with dialog_actions():
                self.close_button = secondary_button('閉じる', self.dialog.close, outline=True, testid='automation-close')
        self.dialog.on('keydown', js_handler='''event => {
            if (event.key === 'Escape' && (event.isComposing || event.keyCode === 229))
                event.stopPropagation();
        }''')
        self.dialog.on('hide', self.hide)
        self.render_summary()

    async def open_recovery(self):
        if self.shell.get_recovery_view is not None:
            await self.shell.get_recovery_view.open()
        else:
            view = self.shell.request_status_view
            if view is not None and view.confirm_button.visible and view.confirm_button.enabled:
                self.dialog.close()
                if self.client.has_socket_connection:
                    self.client.run_javascript(
                        f"document.getElementById('{view.stop_details.html_id}').open = true")
                await view.confirm_gate()

    def select(self, key):
        if not self.available(key) and any(self.available(k) for k in PROCESSES):
            return
        self.selected = key
        # QDialog applies initial focus without interrupting focus already inside.
        self.close_button.props['data-autofocus'] = '' if not self.tabs[key].enabled else None
        if key not in self.views and self.available(key):
            with self.panels[key]:
                factory = SchedulerView if key == 'scheduler' else MetadataView
                self.views[key] = factory(self.services, hosted=True)
                if key == 'scheduler':
                    summary = self.current[key]
                    self.views[key].update_automation_controls(summary.state, summary.running, next_display=summary.next)
        for name, panel in self.panels.items():
            active = key == name
            panel.set_visibility(active)
            tab = self.tabs[name]
            tab.props.update({'aria-selected': str(active).lower(), 'tabindex': 0 if active else -1,
                              'data-autofocus': '' if active and tab.enabled else None})
            if name in self.views:
                self.views[name].set_detail_active(active)
        self.log.show_tab('scheduler')
        self.focus_tab()

    def focus_tab(self):
        if self.client.has_socket_connection and self.dialog.value:
            target = self.tabs[self.selected]
            selector = 'automation-close' if not target.enabled else f'automation-{self.selected}'
            self.client.run_javascript(f"""requestAnimationFrame(() =>
                document.querySelector('[data-testid={selector}]')?.focus({{preventScroll:true}}))""")

    def hide(self):
        for view in self.views.values():
            view.set_detail_active(False)
        self.log.show_tab('download')
        if self.client.has_socket_connection:
            self.client.run_javascript(f"""requestAnimationFrame(() => {{
                const dialog = document.getElementById({json.dumps(self.dialog.html_id)});
                if (!dialog?.querySelector('.q-dialog__inner'))
                    window.pvFocus.restore({{origin: document.getElementById({json.dumps(self.return_button.html_id)}), excluded: dialog}});
            }})""")

    def close(self):
        self.timer.cancel()
        for view in self.views.values():
            view.close()
        if self.log is not None:
            self.log.close()
