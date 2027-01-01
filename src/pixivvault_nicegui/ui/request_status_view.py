"""Value-free, per-operation request retry progress on every application tab."""
import asyncio

from nicegui import ui

from ..job_failure import job_failure_text
from .network_stop_message import AUTH_RECOVERY, FORBIDDEN_SCOPE, SAVED_VIEWING, VIEWING_SCOPE
from ..request_policy import is_pinned_notice, is_rate_stop_notice
from .action_controls import notice_role, secondary_button, status_label
from .management_dialog import focus_region, remember_focus


def _displayed_records(records, acknowledged):
    messages = [record for record in records
                if record['phase'] != 'requesting' or record['attempt'] > 1]

    def priority(record):
        if record.get('stop_cause') == 'verification_pending':
            return 5
        if is_pinned_notice(record):
            return 3 if record.get('notice_id') in acknowledged else 4
        if is_rate_stop_notice(record):
            return 2
        return int(_important(record))

    ranked = sorted(enumerate(messages), key=lambda entry: (priority(entry[1]), entry[0]), reverse=True)
    ordered = sorted(ranked[:3], key=lambda entry: (-priority(entry[1]), entry[0]))
    visible = [record for _, record in ordered]
    overflow = [record for _, record in sorted(ranked[3:])]
    return visible, overflow


def _important(record):
    return (is_pinned_notice(record) or record['phase'] in ('stopped', 'failed')
            or 'failure_code' in record)


_RATE_STOP_SCOPE = ('同じ通信の仕組みを使う取得は、この起動中は停止しています。'
                    '今回の停止は再起動後に残る停止として記録しません。')
_RATE_STOP_NEXT = 'アプリを起動し直した後、必要な取得を手動でやり直してください。'
_RATE_STOP_PAST = ('再起動後も、過去に記録した通信停止は残ります。'
                   'サーバー指定の待機期限も有効です。自動再送は行いません。')


_VERIFICATION_429 = ('HTTP 429 の応答で認証が必要な可能性があるため、通信を保留しています。'
                     '指定待機時間（Retry-After）が過ぎてから、設定で認証を確認してください。')
_RETRY_AFTER = ('HTTP 429 の指定待機時間（Retry-After）があるため、今回の操作を中止しました。'
                '指定時刻を過ぎれば、再起動せずに手動で再開できます。')


def _rate_stop_reason(record):
    attempt, limit = record['attempt'], record['limit']
    cause = record.get('stop_cause')
    if cause == 'retry_after':
        return _RETRY_AFTER
    if cause == 'verification_429':
        return _VERIFICATION_429
    if cause == 'shared_limit' or cause is None and attempt < limit:
        return (f'今回のHTTP 429: この操作の試行 {attempt}/{limit}（この回は送信前に停止）。'
                '別の取得処理が429の試行上限に達したため、通信を止めています。'
                'この操作自身は試行上限に達していません。')
    if cause == 'cleanup_429':
        return (f'HTTP 429 の応答を受けました。試行 {attempt}/{limit}。'
                '通信の終了を確認できなかったため、再試行を中止しました。')
    if cause == 'shared_cleanup_429':
        return (f'試行 {attempt}/{limit} は送信前に停止しました。'
                '別の取得処理が HTTP 429 の応答後に終了を確認できなかったため、通信を止めています。')
    if cause == 'own_limit':
        return (f'今回のHTTP 429: この操作の試行 {attempt}/{limit}。'
                'この操作自身が429の試行上限に達したため、通信を止めています。')
    return (f'今回のHTTP 429: この操作の試行表示 {attempt}/{limit}。429の試行上限に達したため、通信を止めています。'
            'この記録には停止原因の処理が残っていないため、この操作自身か別の取得処理かは特定できません。')


def retry_status_text(records, *, acknowledged=(), limit=3, countdown=True, compact=False,
                      process_rate_stopped=False):
    messages=[]
    cancelled = sum(record['phase'] == 'cancelled' and not _important(record) for record in records)
    cancelled_added = False
    for record in records:
        if record.get('stop_cause') == 'verification_pending':
            messages.append(_VERIFICATION_429 if record.get('remaining_seconds', 0) > 0
                            else job_failure_text('verification_pending'))
            continue
        if is_pinned_notice(record) and record.get('notice_id') in acknowledged:
            if record.get('stop_cause') == 'durable_gate':
                messages.append(f'確認済み　通信停止中（HTTP {record["status"]}）')
            elif record.get('stop_cause') == 'gate_busy':
                messages.append('確認済み　同時に実行中の処理があり、取得を見送りました。')
            elif record.get('gate_problem') == 'uncertain':
                messages.append('確認済み　前の通信結果は不明です。')
            else:
                messages.append('確認済み　通信の状態を確認できません。' + _storage_authority_text(record))
            continue
        phase=record['phase'];attempt=record['attempt'];attempt_limit=record['limit'];status=record['status']
        reason=f'HTTP {status}' if status is not None else '通信エラー'
        if phase=='waiting':
            remaining = f'・残り約{record["remaining_seconds"]}秒' if countdown else ''
            message = (f'{reason}のため再試行待機中: 試行 {attempt}/{attempt_limit}{remaining}'
                       f'（待機設定 {record["wait_seconds"]:g}秒）')
            if status==429:
                message += ('。今回の429は、初回を含む設定回数まで再試行します。再起動後に残る停止として記録しません。'
                            'サーバー指定の待機期限は再起動後も有効です。')
            messages.append(message)
        elif phase=='requesting' and attempt>1:
            messages.append(f'取得を再試行中: 試行 {attempt}/{attempt_limit}')
        elif phase=='stopped' and record.get('stop_cause')=='durable_gate':
            if status == 403:
                messages.append('通信を止めています（HTTP 403・アクセス拒否）。' + FORBIDDEN_SCOPE)
                continue
            guidance = {
                401: 'ログイン情報を確認してください。',
                429: 'アクセスが制限されました。取得停止の理由を確認してください。' + AUTH_RECOVERY,
            }.get(status, '取得停止の理由を確認してください。')
            messages.append('通信を止めています。' + guidance + VIEWING_SCOPE)
        elif record.get('stop_cause') == 'gate_busy':
            messages.append('別の通信が実行中か確認と競合したため、今回の取得で状態を確認できませんでした。')
        elif phase=='stopped' and record.get('stop_cause')=='gate_unverified':
            subject = '前の通信結果' if record.get('gate_problem') == 'uncertain' else '通信の状態'
            messages.append(f'{subject}を確認できないため、取得を止めています。'
                            + VIEWING_SCOPE + '取得停止の理由を確認してください。' + _storage_authority_text(record))
        elif phase == 'stopped' and record.get('stop_cause') == 'retry_pending':
            messages.append(job_failure_text('retry_pending'))
        elif phase == 'stopped' and record.get('stop_cause') == 'verification_429':
            messages.append(_VERIFICATION_429)
        elif phase == 'stopped' and record.get('stop_cause') == 'retry_after':
            messages.append(_RETRY_AFTER)
        elif phase=='stopped' and status==429:
            messages.append(_rate_stop_reason(record) + VIEWING_SCOPE + (_RATE_STOP_NEXT if compact else
                            _RATE_STOP_SCOPE + _RATE_STOP_NEXT + _RATE_STOP_PAST))
        elif phase in ('stopped','failed'):
            messages.append(f'{reason}: 試行 {attempt}/{attempt_limit}で取得を終了しました。')
        elif 'failure_code' in record:
            messages.append(job_failure_text(record['failure_code']) or '取得に失敗しました。')
        elif phase=='cancelled':
            if not cancelled_added:
                count = f'（{cancelled} 件）' if cancelled > 1 else ''
                guidance = ('再開にはアプリの再起動が必要です。' if process_rate_stopped
                            else '必要な場合は、もう一度お試しください。')
                messages.append(f'取得または待機を中止しました{count}。{guidance}')
                cancelled_added = True
    return '\n'.join(messages if limit is None else messages[-limit:])


def _storage_authority_text(record):
    return {('local',): '（この端末側）', ('shared',): '（共有側）',
            ('local', 'shared'): '（端末側・共有側）'}.get(tuple(sorted(record.get('gate_owners', ()))), '')


def _stop_heading(record):
    # The header has only one line; keep codes, scope and counters in the disclosure.
    cause = record.get('stop_cause')
    if cause == 'verification_pending':
        return ('通信保留中。待機後に設定で認証を確認' if record.get('remaining_seconds', 0) > 0
                else '通信保留中。設定で認証を確認')
    if cause == 'gate_busy':
        return '通信記録を使用中。お待ちください'
    if cause == 'gate_unverified':
        return ('前の通信結果が不明。詳細を確認' if record.get('gate_problem') == 'uncertain'
                else '通信状態が不明。詳細を確認')
    if is_rate_stop_notice(record):
        return 'アクセス制限。再起動後に手動再開'
    if cause == 'durable_gate':
        return {401: '取得停止。ログイン情報を確認',
                403: 'アクセス拒否で全取得停止。詳細を確認',
                429: '以前の停止は再起動で解除されません'}.get(record['status'], '取得停止。詳細を確認')
    return '取得停止。詳細を確認'


def _stop_details_heading(record):
    scope = _storage_authority_text(record)
    cause = record.get('stop_cause')
    if cause == 'verification_pending':
        return '通信保留中'
    if cause == 'gate_unverified':
        state = '前の通信結果が不明' if record.get('gate_problem') == 'uncertain' else '通信の状態を確認できません'
        return state + scope
    if cause == 'gate_busy':
        return '別の処理が通信記録を使用中' + scope
    if is_rate_stop_notice(record):
        return f'取得停止中（HTTP 429・{record["attempt"]}/{record["limit"]}）' + scope
    if record['status'] is not None:
        return f'取得停止中（HTTP {record["status"]}）' + scope
    return '取得停止中' + scope


def _set_prop(element, key, value):
    # Assigning an equal NiceGUI prop still sends an element update.
    if element.props.get(key) != value:
        element.props[key] = value


class RequestStatusView:
    def __init__(self, policy, *, prefix="request-retry", compact=False, shared_recovery_available=False):
        self.policy = policy
        self.compact = compact
        self.shared_recovery_available = shared_recovery_available
        self.stop_summary = ''
        self._closed = False
        self._dismissed = set()
        self._acknowledged = {}
        self._shown_important = set()
        self._shown_pinned = {}
        self._dismiss_revision = 0
        self._expanded = False
        self._confirming = False
        self._has_controls = False
        gate_prefix = prefix.removesuffix("-retry") + "-gate"
        with ui.element('div').classes('w-full') as self.root:
            self.label = status_label(testid=f'{prefix}-status', classes='pv-subtitle pv-request-status')
            self.progress = status_label(testid=f'{prefix}-progress', classes='pv-subtitle pv-request-status pv-warning-banner')
            if compact:
                with ui.element('details').classes('pv-request-stop-details').style('flex:0 0 auto') as self.stop_details:
                    with ui.element('summary').classes('pv-hit28 pv-focus-ring').props(
                            f'data-testid={prefix}-stop-details-toggle'):
                        ui.label('停止の詳細')
                    with ui.column().classes('pv-request-stop-supplement pv-focus-ring gap-2').props(
                        f'tabindex=0 data-testid={prefix}-stop-details-text') as stop_supplement:
                        self.stop_reason = status_label(
                            testid=f'{prefix}-stop-reason', classes='pv-subtitle whitespace-pre-line')
                        self.restart_guidance = status_label(
                            '再起動が必要です。' + _RATE_STOP_SCOPE + _RATE_STOP_NEXT + _RATE_STOP_PAST,
                            testid=f'{prefix}-stop-restart', classes='pv-subtitle')
                        if not shared_recovery_available:
                            self.shared_recovery_reason = status_label(
                                '共有側の通信記録に接続できないため、この画面では回復できません。',
                                testid='shared-get-recovery-unavailable', classes='pv-subtitle')
                            self.shared_recovery_button = secondary_button(
                                '取得停止の確認・回復', testid='shared-get-recovery-open')
                            self.shared_recovery_button.disable()
                            self.shared_recovery_button.props['aria-describedby'] = self.shared_recovery_reason.html_id
            self.more_button = secondary_button('', self.toggle_more, testid=f'{prefix}-more')
            self.details = status_label(testid=f'{prefix}-details', classes='pv-subtitle pv-request-status')
            self.detail_progress = status_label(testid=f'{prefix}-details-progress', classes='pv-subtitle pv-request-status')
            self.progress_announcement = ui.label().classes('pv-retry-announcement').props(
                f'aria-atomic=true data-testid={prefix}-progress-announcement')
            self.progress_announcement.props['role'] = notice_role()
            self._build_gate_controls(gate_prefix)
            if compact:
                self.unrecheckable_status.move(stop_supplement)
            self.dismiss_button = secondary_button('閉じる', testid=f'{prefix}-dismiss')
            self.dismiss_button.props['aria-label'] = '取得の通知を閉じる'
            self.dismiss_button.on(
                'click', self._dismiss_rendered,
                js_handler=f"() => emit({{revision:document.getElementById('{self.dismiss_button.html_id}')?.dataset.noticeRevision}})",
            )
        focus_region(self.root)
        self.refresh()
        self.timer = ui.timer(.2, self.refresh)
        self._gate_timer = (ui.timer(2, self.recheck_gate)
                            if hasattr(policy, 'should_watch_gate') else None)

    def _build_gate_controls(self, prefix):
        self.confirm_button = secondary_button('取得停止を再確認', self.confirm_gate,
                                               testid=f'{prefix}-confirm')
        self.confirm_status = status_label(testid=f'{prefix}-confirm-result')
        self.confirm_status.set_visibility(False)
        self.unrecheckable_status = status_label(
            '確認に使える取得経路がないため、ここから通信状態を再確認できません。',
            testid=f'{prefix}-confirm-unavailable', classes='pv-subtitle')

    async def recheck_gate(self):
        if not self._closed and self.policy.should_watch_gate():
            await asyncio.to_thread(self.policy.recheck_gate_notices)
        if not self._closed:
            self.refresh()

    async def confirm_gate(self):
        if self._closed or self._confirming or not self.policy.can_confirm_gate_notices():
            return
        self._confirming = True
        self.confirm_button.set_enabled(False)
        self.confirm_status.set_text('取得できる状態か確認しています…')
        self.confirm_status.set_visibility(True)
        try:
            cleared = await asyncio.to_thread(self.policy.confirm_gate_notices)
            if not self._closed:
                self.confirm_status.set_visibility(not cleared)
                if not cleared:
                    self.confirm_status.set_text('取得停止の原因が解消したことを確認できませんでした。')
        finally:
            self._confirming = False
            if not self._closed:
                self.confirm_button.set_enabled(True)
                self.refresh()

    def refresh(self):
        if self._closed:
            return
        records = self.policy.progress_snapshot()
        current_ids = {record.get('notice_id') for record in records}
        self._dismissed.intersection_update(current_ids)
        owners = {record['notice_id']: frozenset(record.get('gate_owners', ()))
                  for record in records if 'notice_id' in record and is_pinned_notice(record)}
        self._acknowledged = {key: confirmed for key, confirmed in self._acknowledged.items()
                              if owners.get(key) == confirmed}
        records = [record for record in records if record.get('notice_id') not in self._dismissed]
        displayed, overflow = _displayed_records(records, self._acknowledged)
        self._expanded = self._expanded and bool(overflow)
        visible = displayed + (overflow if self._expanded else [])
        important = [record for record in visible if _important(record)]
        shown_important = {record['notice_id'] for record in important
                           if record.get('stop_cause') != 'verification_pending'
                           if 'notice_id' in record and record['notice_id'] not in self._acknowledged}
        shown_pinned = {record['notice_id']: owners[record['notice_id']] for record in important
                        if 'notice_id' in record and is_pinned_notice(record)}
        if (shown_important, shown_pinned) != (self._shown_important, self._shown_pinned):
            self._dismiss_revision += 1
            self.dismiss_button.props['data-notice-revision'] = str(self._dismiss_revision)
        check = getattr(self.policy, 'can_confirm_gate_notices', None)
        can_confirm = check is not None and check()
        has_controls = bool(shown_important or overflow or can_confirm)
        if has_controls and not self._has_controls:
            remember_focus(self.root)
        self._has_controls = has_controls
        self._shown_important, self._shown_pinned = shown_important, shown_pinned
        tone = 'pv-alert-banner' if important or any(map(is_pinned_notice, overflow)) else 'pv-warning-banner'
        if tone not in self.label.classes:
            self.label.classes(remove='pv-alert-banner pv-warning-banner', add=tone)
        heading = ''
        if self.compact:
            heading = self._render_stop_details(displayed, can_confirm)
        # The session stop can outlive a dismissed notice or originate in another reader.
        process_rate_stopped = getattr(self.policy, '_rate_stopped', False) is True
        announcements = self._render_lines(displayed, self.label, self.progress, heading=heading,
                                           process_rate_stopped=process_rate_stopped)
        pins = sum(is_pinned_notice(record) for record in overflow)
        summary = f'ほか {len(overflow)} 件' + (f'（停止 {pins} 件）' if pins else '')
        self.more_button.set_text('明細を閉じる' if self._expanded else summary)
        _set_prop(self.more_button, 'aria-expanded', str(self._expanded).lower())
        self.more_button.set_visibility(bool(overflow))
        announcements += self._render_lines(overflow if self._expanded else [],
                                            self.details, self.detail_progress,
                                            process_rate_stopped=process_rate_stopped)
        self.progress_announcement.set_text(retry_status_text(
            announcements, limit=None, countdown=False, process_rate_stopped=process_rate_stopped))
        self.dismiss_button.set_visibility(bool(self._shown_important))
        self.confirm_button.set_visibility(can_confirm)
        if not can_confirm:
            self.confirm_status.set_visibility(False)
        self.unrecheckable_status.set_visibility(
            not can_confirm and any((is_pinned_notice(record) or is_rate_stop_notice(record))
                                    and record.get('stop_cause') != 'verification_pending' for record in records))
        self.root.set_visibility(bool(displayed))

    def _render_stop_details(self, displayed, can_confirm):
        alerts = [record for record in displayed if _important(record)]
        # Exhausting a single request's retries also ends in phase 'stopped'.
        stops = [record for record in alerts if is_pinned_notice(record) or is_rate_stop_notice(record)]
        rate_stop = any(map(is_rate_stop_notice, stops))
        _set_prop(self.label, 'data-rate-stop', str(rate_stop).lower())
        self.stop_details.set_visibility(bool(stops or can_confirm))
        self.restart_guidance.set_visibility(rate_stop)
        if not self.shared_recovery_available:
            needs_shared_route = any(
                is_pinned_notice(record) and 'shared' in record.get('gate_owners', ()) for record in stops)
            self.shared_recovery_button.set_visibility(needs_shared_route)
            self.shared_recovery_reason.set_visibility(needs_shared_route)
        self.stop_reason.set_text('\n'.join(
            ('確認済み　' if record.get('notice_id') in self._acknowledged else '')
            + (_stop_details_heading(record) + '：' if record in stops else '')
            + (_rate_stop_reason(record) + VIEWING_SCOPE if is_rate_stop_notice(record) else retry_status_text([record]))
            for record in alerts
        ) if stops else '')
        if not stops:
            self.stop_summary = ''
            return ''
        # Prefer the shared authority whenever it needs the explicit recovery route.
        record = next((record for record in stops if 'shared' in record.get('gate_owners', ())), stops[0])
        heading = _stop_heading(record)
        self.stop_summary = '' if record.get('stop_cause') == 'gate_busy' else heading + '。' + SAVED_VIEWING
        if record.get('notice_id') in self._acknowledged:
            heading = '確認済み　' + heading
        return heading + (f'＋{len(alerts) - 1}件' if len(alerts) > 1 else '')

    def _render_lines(self, records, main, progress, *, process_rate_stopped, heading=''):
        alerts = [record for record in records if _important(record)]
        routine = [record for record in records if not _important(record)]
        countdown = any(record['phase'] == 'waiting' for record in routine)
        _set_prop(main, 'role', notice_role(important=bool(alerts)))
        if not alerts and countdown:
            _set_prop(main, 'aria-live', 'off')
        elif 'aria-live' in main.props:
            main.props.pop('aria-live')
        _set_prop(progress, 'aria-live', 'off' if countdown else 'polite')
        for label, lines in ((main, alerts or routine), (progress, routine if alerts else [])):
            message = heading if label is main and heading else retry_status_text(
                lines, acknowledged=self._acknowledged, limit=None, process_rate_stopped=process_rate_stopped)
            label.set_text(message)
            _set_prop(label, 'title', message)
            label.set_visibility(bool(message))
        # A lane with a countdown is silent. Announce every routine state
        # in that lane from the separate status, without its ticking seconds.
        return routine if countdown else []

    def toggle_more(self):
        self._expanded = not self._expanded
        self.refresh()

    def _dismiss_rendered(self, event):
        if self._closed:
            return
        self.refresh()
        if event.args == {'revision': str(self._dismiss_revision)}:
            self.dismiss()

    def dismiss(self):
        self._acknowledged.update((key, owners) for key, owners in self._shown_pinned.items()
                                  if key in self._shown_important)
        self._dismissed.update(self._shown_important - self._shown_pinned.keys())
        self.refresh()

    def close(self):
        self._closed = True
        self.timer.cancel()
        if self._gate_timer is not None:
            self._gate_timer.cancel()
