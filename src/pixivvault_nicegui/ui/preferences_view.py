"""Per-client explicit settings form; unsupported consumers remain unavailable."""
import asyncio
from contextlib import contextmanager
from importlib.util import find_spec
from importlib import import_module
from pathlib import Path
import inspect
import json
from nicegui import background_tasks, ui
from .deferred_slot import DeferredSlot
from .management_dialog import managed_dialog
from .action_controls import (
    danger_button, dialog_actions, dialog_card, notify_action, outlined_input, outlined_select, primary_button, secondary_button,
)
from .. import __version__
from ..preferences import SPECS, SPEC_BY_KEY, PreferencesConflict, PreferencesError, download_interval_choices
from ..legacy_metadata_export import LegacyMetadataExportError
from ..lightweight_backup import (
    LightweightBackupError, RESTORE_GUIDE_SECTIONS, format_bytes,
)
from ..notifications import windows_notifications_available


_BACKUP_ITEM_LABELS = {
    'storage': '作品やフォロー一覧の保存記録',
    'learning': '学習・閲覧履歴',
    'preferences': '設定',
    'jobs': '取得などの作業履歴',
}

_BACKUP_FAILURE_LABELS = {
    'invalid_destination': 'このフォルダは保存先に使えません。アプリのデータがある場所とは別のフォルダを選んでください。',
    'permission': '保存先フォルダに書き込めません。書き込めるフォルダを選んでください。',
    'disk_space': '保存先の空き容量が足りません。空きのあるフォルダを選んでください。',
    'no_targets': 'まだバックアップできる設定や記録がありません。',
    'source_changed': '作成中に元のデータが変わりました。処理が終わってからやり直してください。',
    'verification_failed': '作成したファイルの確認に失敗しました。有効なバックアップは作成されていません。',
    'invalid_backup': '作成したファイルの確認に失敗しました。有効なバックアップは作成されていません。',
    'io_error': 'ファイルを読み書きできませんでした。保存先と空き容量を確認してください。',
}

EXTENSION_STATUS_LABELS = {
    'running': '拡張連携: 受付中',
    'unavailable': '拡張連携: ポートを使用できません。既存アプリの終了後に再起動してください。',
    'in_use': '拡張連携: 他のアプリがポートを使用中です（元のPixivVaultなど）。そのアプリを終了して再起動してください。',
    'commands_unavailable': '拡張連携: 受信の準備に失敗しました。保存先の状態を確認して再起動してください。',
    'setting_off': '拡張連携: 設定で停止中です。次回の起動から受け付けます（設定でONに戻せます）。',
    'disabled': '拡張連携: 無効（Cookieと保存先の設定が必要です）',
}

UNAVAILABLE_REASONS = {
    'bookmark_auto_refresh': 'この起動では保存済みブックマーク一覧の読み込み設定を保存できません。',
    'extension_bridge_enabled': 'この起動では拡張機能から受け取った作品を保存できません。保存フォルダーの設定を確認してください。',
    'pixiv_actions_enabled': 'この起動ではPixiv操作の設定を変更できません。',
    'api_retry_count': 'この保存経路は停止して確認後に再試行します。通信の自動再送は未対応です。',
    'api_retry_wait': '429は全体障害として停止します。自動待機・再送は未接続です。',
    'download_interval': '通信間隔の適用先がこの起動では接続されていません。',
    'zip_all_after_download': '作者保存完了後の自動ZIP処理は未接続です。',
    'bookmark_download_mode': '現在の管理保存方式では、既存画像のリンク・移動による配置変更に対応していません。',
    'nana7mi_shaft_refresh_interval_hours': '借用プレミアムの保管庫がこの起動では接続されていません。',
    'discovery_cache_limit_mode': '学習画像の先読みキャッシュは未接続です。',
    'discovery_cache_size_mb': '学習画像の先読みキャッシュは未接続です。',
    'discovery_cache_size_count': '学習画像の先読みキャッシュは未接続です。',
    'pixiv_shared_image_cache_size_mb': '全タブ共有キャッシュへの適用は未接続です。',
    'pixiv_disk_thumbnail_cache_size_gb': '専用ディスクキャッシュへの適用は未接続です。',
    'minimize_to_tray': 'Windowsトレイの接続がこの起動では利用できません。',
    'enable_notifications': 'Windows通知の実行依存（win11toast）がこの環境にはありません。',
    'external_viewer_path': 'この起動では外部ビューアの起動経路が接続されていません。',
    'meta_backfill_enabled': 'この起動ではPixivの取得元または専用保存先が接続されていないため、自動後埋めは動きません。',
    'embed_auto_on_download': '解析モデルが未選択、または画像の参照元がないため、自動の推論は動きません。モデルは上の「画像解析・GPU」で選びます。',
}


def tray_unavailable_reason():
    try:
        missing = find_spec('pystray') is None
    except (ImportError, ValueError):
        missing = False
    if missing:
        return 'Windowsトレイの実行依存（pystray）がこの環境にはありません。'
    try:
        for name in ('pystray', 'PIL.Image', 'PIL.ImageDraw'):
            import_module(name)
    except Exception:
        return 'Windowsトレイの実行依存（pystray または Pillow）を読み込めません。'
    return UNAVAILABLE_REASONS['minimize_to_tray']


def notification_unavailable_reason():
    if windows_notifications_available():
        return 'この起動では Windows 通知が接続されていません。'
    return UNAVAILABLE_REASONS['enable_notifications']
# 元 gui.py の _settings_item_desc 相当（項目の下に出す説明）。
DESCRIPTIONS = {
    'display_image_concurrency': (
        '画面に表示する画像を一度に何枚まで読み込むかを、自分のアカウントと借用で合計して設定します。'
        '保存するとすぐに反映されます。数を増やすと、Pixivのアクセス制限がかかりやすくなります。'),
    'meta_backfill_enabled': (
        'ブックマーク数・いいね数・閲覧数などは、作品ごとに詳細を1回ずつ取りに行かないと分かりません。'
        'ダウンロード中・取得停止中は動かず、終わるまで待ちます。'),
    'embed_auto_on_download': (
        'ダウンロードした画像から、絵柄と構図の特徴を取り出して保存します。'
        'ダウンロードに合わせて進み、次回は続きから再開します。'),
    'external_viewer_path': (
        '画像やZIPを外部ビューアで開くときの実行ファイル（.exe など）を絶対パスで指定します。'
        '空のままにすると、従来どおり Honeyview を自動探索し、見つからない場合は OS の既定アプリで開きます。'),
}
CHOICE_LABELS = {
    'epub':'EPUBのみ', 'txt':'TXTのみ', 'both':'EPUBとTXT両方',
    'gif':'GIF動画', 'mp4':'MP4動画', 'folder':'フォルダ（フレームとJSON）',
    'bytes':'メモリ使用量', 'count':'画像枚数', 'direct':'直下にフラット配置', 'link':'作者別フォルダに配置',
}
# 値だけのラベル表（CHOICE_LABELS）は '1' '6' '12' '24' を ON/OFF・回数・容量の項目と共有するため、
# 項目ごとの表示は別に持つ（元 gui.py:1290-1297 の文言）。
KEY_CHOICE_LABELS = {
    'display_image_concurrency': {'8': '8（推奨）', '9': '9（自己責任）', '10': '10（自己責任）'},
    'visual_preference_mode': {'idle': 'アイドル時に少しずつ', 'manual': '手動のみ'},
    'nana7mi_shaft_refresh_interval_hours': {
        '1':'1時間ごと', '6':'6時間ごと', '12':'12時間ごと', '24':'24時間ごと (1日)', '48':'48時間ごと (2日)',
    },
}
PREFERENCE_GROUP_TITLES = {
    '保存': '保存ポリシー・通知',
    'enable_notifications': '保存ポリシー・通知',
    'Windows': '詳細設定',
}
NETWORK_DETAIL_KEYS = frozenset({'download_interval', 'api_retry_count', 'api_retry_wait',
                                 'display_image_concurrency'})
CACHE_LIMIT_FIELDS = {
    'bytes': 'discovery_cache_size_mb',
    'count': 'discovery_cache_size_count',
}


@contextmanager
def settings_group(title, *, collapsible=False, default_open=True, heading_testid=None, classes=''):
    with ui.column().classes(f'pv-preferences-group {classes}'):
        if collapsible:
            with ui.expansion(title, value=default_open).props('dense header-class=pv-focus-ring').classes('w-full pv-settings-expansion') as expansion:
                if heading_testid is not None:
                    with expansion.add_slot('header'), ui.item_section():
                        heading = ui.label(title).classes('q-item__label')
                        heading.props['data-testid'] = heading_testid
                if default_open:
                    yield expansion
                else:
                    with DeferredSlot().mount_when_expanded(expansion):
                        yield expansion
        else:
            heading = ui.label(title).classes('pv-section-heading pv-serif-heading')
            if heading_testid is not None:
                heading.props['data-testid'] = heading_testid
            yield


TAGGER_ALERT_STATUSES = frozenset({
    '未検出', '読込失敗', 'SHA 不一致', '利用不可（ローカルのフォルダを指定）', 'onnxruntime なし',
})


def visual_status_text(*, phase, error, indexed, pending, generation, worker_available,
                       waiting_for_lease, provider='cuda', analyzing=False, pause_reason=None, **_):
    reasons = {
        'scope_failure': '視覚学習データを読み込めません',
        'lease_failure': '共有 GPU リースを取得できません',
        'lease_release_failure': '共有 GPU リースの解放を確認できません',
        'cuda_failure': 'CUDA 推論に失敗しました',
        'cpu_failure': 'CPU 推論に失敗しました',
        'worker_failure': '視覚学習の解析に失敗しました',
        'thread_start': '解析を開始できません',
    }
    reason = reasons.get(error)
    if waiting_for_lease and phase == 'running':
        reason = '共有 GPU の空き待ち'
    elif phase in ('paused', 'pausing'):
        reason = reason or {
            'disabled': '視覚補正をオフにしました',
            'manual': '実行タイミングを手動に変更しました',
            'cleared': '視覚学習データを削除しました',
            'shared_stop': '共有 GPU の解放が要求されました',
            'user': '停止ボタンで停止しました',
        }.get(pause_reason, '解析を停止しました')
    elif not worker_available:
        reason = reason or '確認済みのアカウントと推論モデルが必要です'
    text = ('一時停止中' if phase in ('paused', 'pausing') else
            '解析中' if phase == 'running' and analyzing and not waiting_for_lease else '待機中')
    device = 'CPU' if provider == 'cpu' else 'GPU（CUDA）'
    parts = [text, f'解析済み {indexed} 件（残り {pending} 件）', f'学習世代 {generation}',
             f'実行先 {device}', '追加 GET 0 件']
    if reason:
        parts.append(reason)
    return ' ／ '.join(parts)


def _set_status_alert(label, active, *, normal_role=None):
    if active:
        label.classes(add='pv-alert-banner')
    else:
        label.classes(remove='pv-alert-banner')
    label.props.set_optional('role', 'alert' if active else normal_role)


def _reveal_control_js(html_id):
    """Keep a deferred control visible until the user takes over or it goes away."""
    return """(() => {
        window.pvStopSettingsReveal?.();
        const id = %s;
        const controller = new AbortController();
        const options = {capture: true, passive: true, signal: controller.signal};
        let frame = 0, target = document.getElementById(id), rebuild = true;
        const stop = () => {
            controller.abort();
            cancelAnimationFrame(frame);
            resize.disconnect();
            mutations.disconnect();
            delete window.pvStopSettingsReveal;
        };
        const schedule = () => {
            if (!frame && !controller.signal.aborted) frame = requestAnimationFrame(reveal);
        };
        const resize = new ResizeObserver(schedule);
        const mutations = new MutationObserver(records => {
            target ??= document.getElementById(id);
            if (target && !target.isConnected) return stop();
            if (records.some(record => record.type === 'childList')) rebuild = true;
            schedule();
        });
        function reveal() {
            frame = 0;
            const el = document.getElementById(id);
            if (target && el !== target) return stop();
            if (!el) return;  // The expansion may not have mounted yet.
            target = el;
            if (rebuild) {
                rebuild = false;
                resize.disconnect();
                // Earlier siblings can move the control without resizing it or the scroll box.
                for (let node = el; node; node = node.parentElement) {
                    resize.observe(node);
                    for (let prev = node.previousElementSibling; prev; prev = prev.previousElementSibling)
                        resize.observe(prev);
                }
            }
            const t = el.matches('input,[tabindex]') ? el : el.querySelector('input,[tabindex="0"]');
            if (!t || t.offsetParent === null) return;
            let box = el.parentElement;
            while (box && !/auto|scroll/.test(getComputedStyle(box).overflowY)) box = box.parentElement;
            const view = box ? box.getBoundingClientRect() : {top: 0, bottom: innerHeight};
            const r = el.getBoundingClientRect();
            if (r.top < Math.max(0, view.top) || r.bottom > Math.min(innerHeight, view.bottom))
                el.scrollIntoView({block: 'center', behavior: 'instant'});
            if (document.activeElement !== t) t.focus({preventScroll: true});
        }
        window.pvStopSettingsReveal = stop;
        addEventListener('keydown', stop, options);
        addEventListener('pointerdown', stop, options);
        addEventListener('click', stop, options);
        addEventListener('wheel', stop, options);
        addEventListener('touchstart', stop, options);
        addEventListener('touchmove', stop, options);
        addEventListener('pagehide', stop, options);
        addEventListener('focusin', schedule, options);
        addEventListener('resize', schedule, options);
        mutations.observe(document.documentElement, {subtree: true, childList: true, attributes: true});
        schedule();
    })()""" % json.dumps(html_id)


class PreferencesView:
    def __init__(self, store, *, enabled_keys=(), unavailable_reasons=None, on_change=None, desktop=None, clear_cache=None, extension_status=None, export_legacy=None, export_metadata=None, create_backup=None, backup_guide=None, pick_backup_folder=None, native_profile=None, following_sync=None, pixiv_actions_mode='readonly', extension_counts=None, extension_reasons=None, extension_snapshot=None, similarity_status=None, resume_similarity=None, tagger=None, on_tagger_change=None, visual_service=None, build_automation=None, build_learning_reset=None, pick_external_viewer=None, readonly_reason=None, saved_tag_status=None, novel_notice=None, backup_unavailable_reason=''):
        if pixiv_actions_mode not in ('readonly', 'enabled', 'preferences'):
            raise ValueError('invalid Pixiv action policy')
        self.pixiv_actions_mode=pixiv_actions_mode
        self.store=store
        self._startup_snapshot_store = store
        self.readonly_reason=readonly_reason
        self.novel_notice = novel_notice
        self.startup_permission = None
        self.startup_options = None
        self._installed_options = ()
        self._startup_generation = None
        self._startup_draft_base = None
        self._startup_profile_draft = None
        self.tagger=tagger
        self.on_tagger_change=on_tagger_change
        self.saved_tag_status=saved_tag_status
        self.similarity_status=similarity_status
        self.resume_similarity=resume_similarity
        self._similarity_timer=None
        self.visual_service = visual_service
        self.build_automation = build_automation
        self.build_learning_reset = build_learning_reset
        self.learning_reset = None
        self._visual_timer = None
        self._visual_confirm = None
        self.uri_button = None
        self._visual_clear_target = None
        self._visual_busy = False
        self._visual_action_error = None
        self._tagger_timer=None
        self._tagger_verify_timer = None
        self._tagger_verifying=0
        self._tagger_pending=False
        self._tagger_verification_failed = False
        self.enabled_keys=frozenset(enabled_keys)
        if not self.enabled_keys.issubset(SPEC_BY_KEY):
            raise ValueError('unknown preference consumer')
        if pixiv_actions_mode != 'preferences':
            self.enabled_keys=self.enabled_keys-{'pixiv_actions_enabled'}
        self.reasons=dict(UNAVAILABLE_REASONS)
        if 'minimize_to_tray' not in self.enabled_keys:
            self.reasons['minimize_to_tray'] = tray_unavailable_reason()
        if 'enable_notifications' not in self.enabled_keys:
            self.reasons['enable_notifications'] = notification_unavailable_reason()
        self.reasons.update(unavailable_reasons or {})
        if pixiv_actions_mode == 'readonly':
            self.reasons['pixiv_actions_enabled']='この起動はGET専用です。この項目は通常起動の設定から変更できます。'
        elif pixiv_actions_mode == 'enabled':
            self.reasons['pixiv_actions_enabled']='起動オプションで有効に固定されています。解除するには起動オプションを変更して再起動してください。'
        self.on_change=on_change
        self.desktop=desktop
        self.pick_external_viewer=pick_external_viewer
        self._external_viewer_picking=False
        self.external_viewer_pick_button=None
        self.external_viewer_clear_button=None
        self.extension_status=extension_status
        self.extension_counts=extension_counts
        self.extension_reasons=extension_reasons
        self.extension_snapshot=extension_snapshot
        self.clear_cache=clear_cache
        self.export_legacy=export_legacy
        self.export_metadata=export_metadata
        self.create_backup=create_backup
        self.backup_guide=backup_guide
        self.backup_unavailable_reason = backup_unavailable_reason
        self.pick_backup_folder=pick_backup_folder
        self.native_profile=native_profile
        self.following_sync=following_sync
        self.export_busy=False
        self.export_message=''
        self.export_button=None
        self.export_metadata_button=None
        self.export_status=None
        self.export_notices=None
        self.backup_busy=False
        self._backup_picking=False
        self.backup_destination=''
        self.backup_message=''
        self.backup_failed=False
        self.backup_destination_input=None
        self.backup_pick_button=None
        self.backup_button=None
        self.backup_retry_folder_button=None
        self.backup_status=None
        self.backup_notices=None
        self.backup_restore_guide=None
        self.backup_folder_details = None
        self.network_details = None
        self.closed=False
        self._epoch=0
        self.opened=False
        self.snapshot=None
        self._pending_apply=set()
        self._carried_values={}
        self._expected_revision=None
        self._finishing=False
        self.controls={}
        self._cache_limit_notes={}
        self._external_viewer_picking=False
        self.external_viewer_pick_button=None
        self.external_viewer_clear_button=None
        self._cache_limit_fields={}
        self.dialog=managed_dialog().props('persistent no-shake data-testid=preferences-dialog')
        self.dialog.on('show', js_handler=f'''() => {{
            // Quasar's first autofocus can run before the heading is focusable.
            // Repair only an unclaimed, topmost settings dialog, not a user's choice.
            const dialog = document.getElementById({json.dumps(self.dialog.html_id)});
            const scope = dialog?.querySelector('.q-dialog__inner');
            const focus = window.pvFocus;
            if (!scope || !focus?.valid(scope)) return;
            const modals = [...document.querySelectorAll('.q-dialog--modal .q-dialog__inner')];
            if (modals.filter(node => focus.valid(node)).at(-1) !== scope ||
                    (scope.contains(document.activeElement) && document.activeElement !== scope)) return;
            const title = document.getElementById(dialog.getAttribute('aria-labelledby'));
            const close = scope.querySelector('[data-testid="preferences-close-top"]');
            const options = {{scope, preserveScroll: true}};
            if (!focus.focusVisible(title, options) && !focus.focusVisible(close, options))
                scope.focus({{preventScroll: true}});
        }}''')
        self.dialog.on('keyup', self._on_dialog_key, js_handler="(event) => { if (event.key === 'Escape') emit({key: event.key}); }")

    def open(self, *, focus_key=None):
        if self._finishing or (self.native_profile is not None and self.native_profile.editing_busy):
            return
        if (self.closed or self.export_busy or self.backup_busy or self._backup_picking
                or (self.learning_reset is not None and self.learning_reset.busy)):
            return
        self._clear_startup_options()
        if self.learning_reset is not None:
            self.learning_reset.close()
            self.learning_reset = None
        self._close_visual_controls()
        self._visual_action_error = None
        if self._similarity_timer is not None:
            self._similarity_timer.cancel()
            self._similarity_timer=None
        if self._tagger_timer is not None:
            self._tagger_timer.cancel()
            self._tagger_timer=None
        self._tagger_verifying=0
        self._tagger_pending=False
        self._tagger_verification_failed = False
        self.opened=True
        self._epoch+=1
        epoch=self._epoch
        self.snapshot=None
        self.network_details = self.backup_folder_details = None
        self._pending_apply=set()
        self._carried_values={}
        self._expected_revision=None
        self._startup_draft_base = None
        self._startup_profile_draft = None
        if self.startup_permission is not None:
            if self.readonly_reason:
                self.enabled_keys = frozenset()
                self._startup_generation = None
            else:
                self._startup_generation = self.startup_permission()
        self._finishing=False
        self.controls={}
        self._cache_limit_notes={}
        self._external_viewer_picking=False
        self.external_viewer_pick_button=None
        self.external_viewer_clear_button=None
        if self.native_profile is not None:
            self.native_profile.deactivate()
        if self.following_sync is not None:
            self.following_sync.deactivate()
        self.dialog.clear()
        with self.dialog, dialog_card(size='lg', classes='pv-preferences-card pv-settings-modal') as card:

            with ui.row().classes('w-full items-center pv-preferences-top'):
                title = ui.label('設定').classes('pv-dialog-title').props('role=heading aria-level=1 tabindex=-1 data-autofocus')
                self.dialog.props['aria-labelledby'] = title.html_id
            message = ''
            with ui.column().classes('w-full pv-preferences-content'):
                if self.readonly_reason:
                    self.readonly_reason_label = ui.label(self.readonly_reason).classes('pv-field-hint').props(
                        'data-testid=preferences-readonly-reason role=status')
                if self.novel_notice:
                    ui.label(self.novel_notice).classes('pv-field-hint').props(
                        'data-testid=preferences-novel-notice role=status')
                try:
                    self.snapshot = self.store.snapshot()
                    self._expected_revision = self.snapshot.revision
                except Exception:
                    message = '設定を読み込めません。保存は行いません。'
                if self.startup_options is None:
                    self._build_profile_settings()
                if self.snapshot is not None:
                    self._build_settings(epoch)
                if self.startup_options is None:
                    self._build_learning_settings(epoch)
                else:
                    # Append newly available groups below the existing inputs.
                    self._startup_sections = ui.element('div').style('display: contents')
                ui.label(f'ver {__version__}').props('data-testid=preferences-version').style(
                    'font-size:11px;color:var(--pv-muted);text-align:center;width:100%')
            with ui.column().classes('w-full pv-preferences-footer'):
                self.status = ui.label(message).classes('pv-subtitle pv-compact-status').props(
                    'data-testid=preferences-status role=status')
                with dialog_actions():
                    self.reload_button = secondary_button(
                        '変更を破棄して再読込', self.open, icon='refresh', outline=True, testid='preferences-reload')
                    self.reload_button.set_visibility(False)
                    def close():
                        if self.native_profile is None:
                            self.close_dialog()
                        else:
                            return self.finish_from_ui()
                    secondary_button('閉じる', close, outline=True, testid='preferences-close-top')
            if self.native_profile is not None:
                self.native_profile.on_conflict = lambda: self.reload_button.set_visibility(True)
        self.dialog.open()
        if focus_key == 'local_saved_tag_backfill_enabled' and hasattr(self, 'saved_tag_backfill'):
            self.tagger_group.open()
            if self.dialog.client.has_socket_connection:
                ui.run_javascript(_reveal_control_js(self.saved_tag_backfill.html_id))
        if focus_key in NETWORK_DETAIL_KEYS and self.network_details is not None:
            self.network_details.open()
        if focus_key is not None and focus_key in self.controls and self.dialog.client.has_socket_connection:
            ui.run_javascript(_reveal_control_js(self.controls[focus_key].html_id))

    def _build_settings(self, epoch):
        if not self.readonly_reason:
            ui.label('変更は次の操作から反映されます。実行中の処理には影響しません。').classes('pv-field-hint')
        groups = {}
        for spec in SPECS:
            if spec.group in {'local_tagger_internal', 'ui_internal'} or spec.key == 'grid_card_size_mode':
                continue
            if self.native_profile is not None and spec.key == 'extension_bridge_enabled':
                continue
            title = PREFERENCE_GROUP_TITLES.get(spec.key, PREFERENCE_GROUP_TITLES.get(spec.group, spec.group))
            groups.setdefault(title, []).append(spec)
        self._build_preference_group('保存ポリシー・通知', groups.pop('保存ポリシー・通知', ()),
                                     hint='静止画保存: 保存元の原画像を維持します。画質を変更する設定はありません。')
        for title in ('作品メタデータ', '絵柄・構図の推論'):
            self._build_preference_group(title, groups.pop(title, ()))
        self._build_automation_group()
        with settings_group('設定と履歴のバックアップ', heading_testid='preferences-backup-heading'):
            ui.label(
                'アプリの設定、作品の保存記録、学習や取得の履歴などを保存します。'
            ).classes('pv-field-hint').props('data-testid=preferences-backup-description')
            ui.label(
                '画像ファイル本体、ログイン情報、旧ライブラリの記録は含みません。'
            ).classes('pv-field-hint').props('data-testid=preferences-backup-exclusions')
            selected = ui.label().classes('pv-field-hint break-all').props(
                'data-testid=preferences-backup-current')

            def show_destination(path):
                selected.set_text(f'バックアップ先: {path.strip()}')
                selected.set_visibility(bool(path.strip()))

            show_destination(self.backup_destination)
            self.backup_folder_details = ui.expansion(
                'バックアップ先を指定', value=self.pick_backup_folder is None and self.create_backup is not None
            ).props('dense header-class=pv-focus-ring data-testid=preferences-backup-destination-details').classes(
                'w-full pv-settings-expansion')
            with self.backup_folder_details:
                self.backup_destination_input = outlined_input(
                    'バックアップ保存先フォルダ', value=self.backup_destination
                ).classes('w-full pv-management-input').props('data-testid=preferences-backup-destination')
                self.backup_destination_input.props['title'] = self.backup_destination or ''
                def _update_backup_dest(event):
                    self.backup_destination = event.value or ''
                    event.sender.props.update(title=self.backup_destination)
                    show_destination(self.backup_destination)
                self.backup_destination_input.on_value_change(_update_backup_dest)
                self.backup_pick_button = secondary_button(
                    '保存先フォルダを選ぶ', self.choose_backup_folder, icon='folder_open',
                    outline=True, testid='preferences-backup-pick-folder')
                self.backup_pick_button.set_visibility(self.pick_backup_folder is not None)
            with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                self.backup_button = primary_button(
                    'バックアップを作成', self.run_data_backup, icon='backup',
                    testid='preferences-backup-create')
                self.backup_retry_folder_button = secondary_button(
                    '保存先を選び直す', self.reselect_backup_folder, icon='folder_open',
                    outline=True, testid='preferences-backup-reselect-folder')
            self.backup_unavailable = ui.label().classes('pv-field-hint').props(
                'data-testid=preferences-backup-unavailable')
            with ui.column().classes('w-full gap-0 pv-hide-empty'):
                self.backup_status = ui.label(self.backup_message).classes(
                    'pv-compact-status whitespace-pre-wrap break-all'
                ).props('data-testid=preferences-backup-status role=status')
                _set_status_alert(self.backup_status, self.backup_failed, normal_role='status')
                self.backup_notices = ui.column().classes('w-full gap-0 pv-hide-empty')
            ui.label(
                '新規環境では先に保存先と Cookie を設定します。アプリを終了し、バックアップのコピーを確認。'
                '今のデータ一式を別の場所に退避してから差し替えます。'
            ).classes('pv-field-hint').props('data-testid=preferences-backup-restore-summary')
            self.backup_restore_guide = ui.expansion('復元のしかた（手作業）', value=False).props(
                'dense header-class=pv-focus-ring data-testid=preferences-backup-restore-guide'
            ).classes('w-full pv-settings-expansion')
            with self.backup_restore_guide:
                ui.label(
                    '「直近のバックアップ」は別機能（作品の取得履歴）です。'
                    '元のバックアップには触れず、次の手順でコピーの内容を照合してください。'
                ).classes('pv-field-hint')
                with ui.expansion('上級者向けの手順', value=False).props(
                    'dense header-class=pv-focus-ring data-testid=preferences-backup-restore-advanced'
                ).classes('w-full pv-settings-expansion'):
                    for guide_key, guide_title, guide_lines in (self.backup_guide() if self.backup_guide is not None else RESTORE_GUIDE_SECTIONS):
                        if guide_key == 'manifest':
                            with ui.expansion('詳細コマンドを見る').classes('w-full'):
                                ui.label(guide_title).classes('pv-field-hint')
                                for guide_line in guide_lines:
                                    ui.label(guide_line).classes('pv-field-hint whitespace-pre-wrap break-all')
                        else:
                            ui.label(guide_title).classes('pv-field-hint')
                            for guide_line in guide_lines:
                                ui.label(guide_line).classes('pv-field-hint whitespace-pre-wrap break-all')
            self._sync_backup_controls()
        with settings_group('エクスポート', heading_testid='preferences-export-heading',
                            collapsible=self.native_profile is not None, default_open=False) as export_section:
            if export_section is not None:
                export_section.props['data-testid'] = 'preferences-export-details'
            self.export_metadata_button = secondary_button(
                'DBを書き出す', self.run_metadata_export, icon='archive', outline=True, testid='preferences-export-metadata')
            ui.label('作品メタデータを含むZIPを保存します（画像なし）。').classes('pv-field-hint')
            self.export_images = ui.expansion('画像付きエクスポート').props(
                'dense header-class=pv-focus-ring data-testid=preferences-export-images').classes('w-full pv-settings-expansion')
            with self.export_images, DeferredSlot().mount_when_expanded(self.export_images):
                ui.label('参照用データベース、作品メタデータ、指定した画像フォルダーをZIPに保存します。').classes('pv-field-hint')
                ui.label('重複画像は1回だけ保存します。元のパスに戻す手順はZIP内の RESTORE_IMAGES.txt にあります。').classes('pv-field-hint')
                self.export_button = secondary_button(
                    'DBと画像をZIPへ保存', self.run_legacy_export, icon='archive', outline=True, testid='preferences-export-db')
                self.export_unavailable = ui.label('この起動では参照用データベースと専用設定保存先の両方が必要です。').classes('pv-field-hint')
            with ui.column().classes('w-full gap-0 pv-hide-empty'):
                self.export_status=ui.label(self.export_message).classes('pv-compact-status').props('data-testid=preferences-export-status role=status')
                self.export_notices=ui.column().classes('w-full gap-0 pv-hide-empty')
            self._sync_export_controls()

        self._build_preference_group('詳細設定', groups.pop('詳細設定', ()))
        with settings_group('ブラウザ拡張機能', collapsible=True, default_open=False):
            self._extension_settings = ui.element('div').style('display: contents')
            with self._extension_settings:
                self._build_extension_settings()

        self._build_preference_group('キャッシュ', groups.pop('キャッシュ', ()))
        for title, specs in groups.items():
            regular = [spec for spec in specs if spec.key not in NETWORK_DETAIL_KEYS]
            details = [spec for spec in specs if spec.key in NETWORK_DETAIL_KEYS]
            if regular:
                self._build_preference_group(title, regular)
            if details:
                self._build_preference_group('通信の詳細設定（通常は変更不要）', details, network=True)
        with settings_group('画像キャッシュ'):
            self.clear_cache_button = secondary_button('画像キャッシュを削除', lambda:self._clear_cache(epoch), icon='delete_outline', outline=True, testid='preferences-clear-cache')
            self.clear_cache_button.set_enabled(self.clear_cache is not None)
            ui.label('アプリ全体で表示した作品・作者のサムネイル画像キャッシュを削除します。保存した作品は削除しません。').classes('pv-field-hint')
        self._build_tagger_settings(epoch)

        self.controls['discovery_cache_limit_mode'].on_value_change(
            lambda _: self._sync_cache_limit_visibility()
            if self.opened and not self.closed and self._epoch == epoch else None)
        self._sync_cache_limit_visibility()

    def _build_preference_group(self, title, specs, *, hint=None, network=False):
        visual = title == '絵柄・構図の推論' and self.visual_service is not None
        with settings_group(title, collapsible=network, default_open=not network) as section:
            if network:
                self.network_details = section
                section.props['data-testid'] = 'preferences-network-details'
            if hint:
                ui.label(hint).classes('pv-field-hint')
            with ui.element('div').classes('pv-settings-fields'):
                for spec in specs:
                    wide = (spec.key in ('meta_backfill_enabled', 'embed_auto_on_download', 'extension_bridge_enabled', 'external_viewer_path')
                            or spec.key.startswith('visual_preference_'))
                    with ui.column().classes('pv-settings-field' + (' pv-settings-wide' if wide else '')) as field:
                        if spec.key in CACHE_LIMIT_FIELDS.values():
                            self._cache_limit_fields[spec.key] = field
                        value = self.snapshot.values[spec.key]
                        if spec.key == 'pixiv_actions_enabled' and self.pixiv_actions_mode != 'preferences':
                            value = '1' if self.pixiv_actions_mode == 'enabled' else '0'
                        if spec.choices == ('0', '1'):
                            # Keep the QToggle model identical to the stored/acknowledged values.
                            control = ui.switch(spec.label, value=value).classes('pv-filter-switch pv-hit28').props(
                                'dense true-value=1 false-value=0')
                        elif not spec.choices:
                            placeholder = ('空欄＝従来どおり自動探索（例: Z:/Backup-Example'
                                           if spec.key == 'external_viewer_path' else None)
                            control = outlined_input(spec.label, value=value, placeholder=placeholder).classes('w-full pv-management-input')
                            control.props['title'] = value or ''
                        else:
                            labels = KEY_CHOICE_LABELS.get(spec.key, {})
                            choices = download_interval_choices(value) if spec.key == 'download_interval' else spec.choices
                            options = {v: labels.get(v, CHOICE_LABELS.get(v, v)) for v in choices}
                            control = outlined_select(options, label=spec.label, value=value).classes('w-full')
                        control.props['data-testid'] = f'preference-{spec.key}'
                        control.props['data-value']=str(control.value or '')
                        def acknowledge(event, control=control, text_field=not spec.choices):
                            text = str(event.value or '')
                            control.props['data-value']=text
                            if text_field:
                                control.props['title']=text
                            control.update()
                        control.on_value_change(acknowledge)
                        control.set_enabled(spec.key in self.enabled_keys)
                        self.controls[spec.key]=control
                        if spec.key == 'external_viewer_path':
                            with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                                if self.pick_external_viewer is not None or self.startup_options is not None:
                                    self.external_viewer_pick_button = secondary_button(
                                        '実行ファイルを選択', self.choose_external_viewer,
                                        icon='folder_open', outline=True, testid='preference-external_viewer_path-pick')
                                    self.external_viewer_pick_button.set_visibility(self.pick_external_viewer is not None)
                                    self.external_viewer_pick_button.set_enabled(spec.key in self.enabled_keys)
                                self.external_viewer_clear_button = secondary_button(
                                    '自動探索に戻す', self.clear_external_viewer,
                                    outline=True, testid='preference-external_viewer_path-clear')
                                self.external_viewer_clear_button.set_enabled(spec.key in self.enabled_keys and bool(control.value))
                                control.on_value_change(lambda event: self.external_viewer_clear_button.set_enabled(
                                    'external_viewer_path' in self.enabled_keys and bool(event.value)))
                        if spec.key in DESCRIPTIONS:
                            ui.label(DESCRIPTIONS[spec.key]).classes('pv-field-hint').props(
                                f'data-testid=preference-description-{spec.key}')
                        if spec.key == 'embed_auto_on_download':
                            self._similarity_settings = ui.element('div').style('display: contents')
                            with self._similarity_settings:
                                self._build_similarity_settings()
                        if spec.key == 'visual_preference_thumb_prefetch':
                            ui.label('解析中に、まだ表示していない候補のサムネイルを追加取得します。').classes('pv-field-hint')
                        if self.readonly_reason:
                            continue  # One explanation above the read-only fields.
                        if spec.key == 'pixiv_actions_enabled':
                            notice=('変更は保存直後から適用されます。Cookieの参照先が必要です。'
                                    if spec.key in self.enabled_keys else self.reasons[spec.key])
                            ui.label(notice).classes('pv-field-hint').props('data-testid=preference-pixiv-actions-mode')
                        elif spec.key == 'extension_bridge_enabled' and spec.key in self.enabled_keys:
                            ui.label('変更は次回の起動から適用されます。実行中の受信は止めません。127.0.0.1（このPC内）だけで受け付けます。').classes(
                                'pv-field-hint').props('data-testid=preference-extension-bridge-note')
                        elif spec.key == 'bookmark_download_mode' and spec.key in self.enabled_keys:
                            ui.label('設定保存だけでは通信しません。通常起動では、マイブックマークの「再読込」が成功してから、そのアカウントの保存配置に適用します。').classes(
                                'pv-field-hint').props('data-testid=preference-bookmark-account-gate')
                        elif spec.key not in self.enabled_keys:
                            if spec.key in ('meta_backfill_enabled', 'embed_auto_on_download'):
                                ui.label(f'設定: {"ON" if value == "1" else "OFF"} ／ 今回の起動: 停止中').classes('pv-field-hint')
                            note=ui.label(self.reasons.get(spec.key,'この起動では適用先が接続されていません。')).classes('pv-field-hint').props(
                                f'data-testid=preference-unavailable-{spec.key}')
                            if spec.key in CACHE_LIMIT_FIELDS.values():
                                self._cache_limit_notes[spec.key]=note

            if visual:
                self._build_visual_group()

    def _build_profile_settings(self):
        def build_following():
            if self.following_sync is not None:
                with settings_group('フォロー中リストの同期', classes='pv-settings-follow'):
                    self.following_sync.build(embedded=True)
        def build_extension():
            if self.snapshot is not None:
                self._build_preference_group('ブラウザ拡張機能との自動連携',
                                             (SPEC_BY_KEY['extension_bridge_enabled'],))
        if self.native_profile is not None:
            with settings_group('基本設定'):
                self.native_profile.edit_allowed = self._can_edit
                self.native_profile.build(embedded=True, after_cookie=build_following,
                                          after_folder=None if self.startup_options is not None else build_extension)
        else:
            build_following()

    def _build_learning_settings(self, epoch):
        if self.build_learning_reset is not None:
            with settings_group('作品の好み・判定履歴', heading_testid='preferences-learning-heading'):
                self.learning_reset = self.build_learning_reset(
                    lambda: self._can_edit() and self._epoch == epoch)

    def _build_automation_group(self):
        if self.build_automation is not None:
            with settings_group('自動処理', heading_testid='preferences-automation-heading'):
                self.build_automation()

    def _build_extension_settings(self):
        protocol_available = self.desktop is not None and getattr(self.desktop, 'protocol', None) is not None
        if not protocol_available:
            ui.label('ブラウザ拡張機能の自動起動: URI起動経路が未接続です。').classes(
                'pv-field-hint').props('data-testid=extension-uri-unavailable')
        if self.extension_status is not None:
            label=EXTENSION_STATUS_LABELS.get(self.extension_status(),'拡張連携: 状態不明')
            ui.label(label).classes('pv-subtitle').props('role=status data-testid=extension-status')
            if self.extension_snapshot is not None or self.extension_counts is not None:
                counts, reasons = self.extension_snapshot() if self.extension_snapshot is not None else (self.extension_counts(), self.extension_reasons() if self.extension_reasons is not None else {})
                ui.label(f"拡張応答（設定を開いた時点）: 成功(200) {counts.get(200,0)}件 / 不正(400) {counts.get(400,0)}件 / 利用不可(503) {counts.get(503,0)}件").props('data-testid=extension-counts')
                if self.extension_snapshot is not None or self.extension_reasons is not None:
                    labels={'framing':'形式不正','invalid_cookie':'Cookie形式不正','invalid_command':'コマンド不正','status_unavailable':'状態取得不可','queue_unavailable':'キュー利用不可','cookie_unavailable':'Cookie受付未確認','cookie_received':'Cookie受付','accepted':'正常応答','unknown':'理由不明'}
                    ui.label('内訳: ' + (' / '.join(f'{status} {labels.get(reason, "理由不明")} {count}' for (status,reason),count in sorted(reasons.items())) or '応答なし')).props('data-testid=extension-reasons')
        if protocol_available:
            self.uri_button = secondary_button('ブラウザ拡張機能の自動起動を設定', self._uri_prompt, outline=True, testid='preferences-uri')
            self.uri_status = ui.label().props('role=status data-testid=preferences-uri-status')
            self._refresh_uri_status()

    def _refresh_uri_status(self):
        try:
            registered = self.desktop.protocol.is_registered()
        except Exception:
            self.uri_status.set_text('自動起動の登録状態を確認できません。')
            return
        self.uri_status.set_text('有効 ─ 自動起動は登録済みです' if registered else '無効 ─ 自動起動は未登録です')

    def _build_tagger_settings(self, epoch):
        if self.tagger is not None:
            with settings_group('ローカルタグ補完モデル（任意）', collapsible=True, default_open=False) as self.tagger_group:
                self.tagger_path=outlined_input('モデルフォルダ', value=self.snapshot.values['local_tagger_path']).classes('w-full pv-management-input').props('data-testid=tagger-path')
                self.tagger_path.props['title'] = self.tagger_path.value or ''
                self.tagger_path.on_value_change(lambda event: event.sender.props.update(title=event.value or ''))
                self.tagger_enabled=ui.switch('タグ補完を自動で使う', value=self.snapshot.values['local_tagger_enabled']=='1').classes('pv-filter-switch pv-hit28').props('data-testid=tagger-enabled')
                self.saved_tag_backfill=ui.switch('タグが無い既存保存作品をバックグラウンドで補完（既定OFF）',
                    value=self.snapshot.values['local_saved_tag_backfill_enabled']=='1').classes('pv-filter-switch pv-hit28').props('data-testid=saved-tag-backfill')
                self.saved_tag_effective=ui.label('').props('role=status data-testid=saved-tag-status')
                self.saved_tag_effective.set_visibility(False)
                self.tagger_effective=ui.label('状態 検証中').props('role=status data-testid=tagger-effective')
                self.tagger_status=ui.label('検証中').props('data-testid=tagger-status')
                self.tagger_runtime_hint=ui.label('推論ランタイム（onnxruntime）未導入のため無効').classes('pv-field-hint')
                self.tagger_runtime_hint.set_visibility(False)
                self._tagger_pending=True
                try:
                    loop=asyncio.get_running_loop()
                except RuntimeError:
                    self._tagger_timer=ui.timer(0.1, lambda: self._sync_tagger_status(epoch))
                else:
                    self._tagger_timer=loop.create_task(self._watch_tagger_status(epoch))
                self._tagger_verify_timer = ui.timer(0.1, lambda: self._verify_tagger(epoch), once=True)

    def _build_visual_group(self):
        with settings_group('絵柄解析の手動操作・データ削除', collapsible=True, default_open=False) as group:
            self._build_visual_controls(group, self._epoch)

    def _build_similarity_settings(self):
        if self.similarity_status is not None:
            self.similarity_status_label=ui.label('').classes('whitespace-pre-line').props('role=status data-testid=preferences-similarity-status')
            self.similarity_resume_button=secondary_button('いま推論する', self._resume_similarity, outline=True, testid='preferences-similarity-resume')
            self._refresh_similarity_status()
            self._similarity_timer=ui.timer(1.0, self._refresh_similarity_status)

    def _build_visual_controls(self, group, epoch):
        self.visual_status_label = ui.label('待機中').classes('pv-subtitle').props(
            'data-testid=preferences-visual-status role=status aria-live=polite')
        self._visual_group = group
        with dialog_actions():
            self.visual_start = primary_button('いま解析する', self._start_visual,
                                               testid='preferences-visual-start')
            self.visual_pause = secondary_button('解析を停止', self._pause_visual,
                                                 outline=True, testid='preferences-visual-pause')
            self.visual_clear = secondary_button('画像の解析データだけを削除…', self._confirm_visual_clear,
                                                 outline=True, testid='preferences-visual-clear').props('aria-haspopup=dialog')
        for button in (self.visual_start, self.visual_pause, self.visual_clear):
            button.set_enabled(False)

        async def refresh():
            await self._refresh_visual_status(epoch)

        self._visual_timer = ui.timer(1.0, refresh)

    async def _refresh_visual_status(self, epoch):
        if not self._can_edit() or epoch != self._epoch or self.visual_service is None:
            return
        generation = self._startup_generation
        state = await asyncio.to_thread(self.visual_service.visual_preference_status)
        if not self._can_edit() or epoch != self._epoch or generation is not self._startup_generation:
            return
        text = visual_status_text(**state)
        if self._visual_action_error:
            text += ' ／ ' + self._visual_action_error
        if self.visual_status_label.text != text:
            self.visual_status_label.set_text(text)
            alert = bool(state['error'] or self._visual_action_error)
            _set_status_alert(self.visual_status_label, alert, normal_role='status')
            self.visual_status_label.style(replace=(
                'color:var(--pv-text);border-color:var(--pv-error-text)' if alert else ''))
            if alert:
                self._visual_group.open()
        phase = state['phase']
        self._visual_clear_target = state['clear_target']
        can_start = phase not in ('running', 'pausing', 'stopping') or (
            phase == 'running' and state.get('automatic', False))
        self.visual_start.set_enabled(not self._visual_busy and state['worker_available'] and can_start)
        self.visual_pause.set_enabled(not self._visual_busy and state['can_clear'] and phase == 'running')
        self.visual_clear.set_enabled(not self._visual_busy and state['can_clear'])

    async def _visual_action(self, action, error, *args):
        if not self._can_edit() or self._visual_busy:
            return
        epoch = self._epoch
        self._visual_busy = True
        self._visual_action_error = None
        try:
            await asyncio.to_thread(action, *args)
        except Exception:
            if self._epoch == epoch:
                self._visual_action_error = error
        finally:
            self._visual_busy = False
            await self._refresh_visual_status(epoch)

    async def _start_visual(self):
        if self.visual_service is not None:
            await self._visual_action(self.visual_service.start_visual_preference, '解析を開始できませんでした。')

    async def _pause_visual(self):
        if self.visual_service is not None:
            await self._visual_action(self.visual_service.pause_visual_preference, '解析の停止を確認できませんでした。')

    def _confirm_visual_clear(self):
        if not self._can_edit() or self._visual_busy or self._visual_confirm is not None:
            return
        expected = self._visual_clear_target
        if expected is None:
            return
        epoch = self._epoch
        generation = self._startup_generation
        with managed_dialog(return_focus=self.visual_clear) as dialog, dialog_card('画像の解析データだけを削除', size='sm'):
            dialog.props['data-testid'] = 'preferences-visual-clear-dialog'
            dialog.props['aria-label'] = '画像の解析データだけを削除'
            ui.label('保存した作品・判定履歴・「似た絵を探す」の解析台帳は削除しません。').classes('pv-subtitle')
            with dialog_actions():
                secondary_button('キャンセル', dialog.close, testid='preferences-visual-clear-cancel').props('autofocus')

                async def clear():
                    dialog.close()
                    if self._can_edit() and self._epoch == epoch and generation is self._startup_generation:
                        await self._visual_action(self.visual_service.clear_visual_preference,
                                                  '視覚学習データの削除を確認できませんでした。', expected)

                danger_button('削除する', clear, testid='preferences-visual-clear-confirm')

        def on_hide():
            if self._visual_confirm is dialog:
                self._visual_confirm = None
            dialog.delete()

        dialog.on('hide', on_hide)
        self._visual_confirm = dialog
        dialog.open()

    def _close_visual_controls(self):
        self._visual_clear_target = None
        if self._visual_timer is not None:
            self._visual_timer.cancel()
            self._visual_timer = None
        if self._visual_confirm is not None:
            self._visual_confirm.close()
            self._visual_confirm = None

    async def _verify_tagger(self, epoch):
        if not self._can_edit() or epoch != self._epoch or self.tagger is None:
            return
        generation = self._startup_generation
        self._tagger_pending=False
        self._tagger_verifying+=1
        self._display_tagger_status('検証中')
        failed = False
        try:
            result = await asyncio.to_thread(self.tagger.verify)
            if not self._can_edit() or self._epoch != epoch or generation is not self._startup_generation:
                return
            latest = self.store.snapshot()
            if self.snapshot is not None and all(latest.values[k] == v for k, v in self.snapshot.values.items() if k != 'local_tagger_receipt'):
                self.snapshot = latest
        except Exception:
            result = '読込失敗'
            failed = True
        finally:
            if epoch == self._epoch and generation is self._startup_generation:
                self._tagger_verifying-=1
        if self._can_edit() and epoch == self._epoch and generation is self._startup_generation:
            self._tagger_verification_failed = failed
            self._display_tagger_status(result)

    def _display_tagger_status(self, result):
        if self.saved_tag_status is not None:
            try:
                text = self.saved_tag_status()
            except Exception:
                text = '再確認が必要' if self.snapshot.values['local_saved_tag_backfill_enabled'] == '1' else ''
            self.saved_tag_effective.set_text(text)
            self.saved_tag_effective.set_visibility(bool(text))
        configured = self.snapshot.values['local_tagger_enabled'] == '1'
        usable = getattr(self.tagger, 'usable', configured and result == '利用可能')
        state = '検証中' if result == '検証中' else ('有効' if usable and result == '利用可能' else '無効')
        runtime_missing = result == 'onnxruntime なし'
        if runtime_missing:
            self.tagger_effective.set_text(f'設定: {"ON" if configured else "OFF"} ／ 今回の起動: 停止中')
        else:
            self.tagger_effective.set_text(f'状態 {state}')
        alert = result in TAGGER_ALERT_STATUSES
        self.tagger_runtime_hint.set_visibility(runtime_missing)
        if self.tagger_status.text == result:
            return
        _set_status_alert(self.tagger_status, alert)
        self.tagger_status.set_text(result)
        if alert:
            self.tagger_group.open()

    async def _watch_tagger_status(self, epoch):
        while not self.closed and self.opened and epoch == self._epoch:
            await asyncio.sleep(0.1)
            self._sync_tagger_status(epoch)

    def _sync_tagger_status(self, epoch):
        if self._can_edit() and self.tagger is not None and epoch == self._epoch and not self._tagger_verifying and not self._tagger_pending:
            # An exception can leave the service's published status unchanged.
            result = '読込失敗' if self._tagger_verification_failed else self.tagger.status
            self._display_tagger_status(result)

    def _sync_cache_limit_visibility(self):
        # Keep both draft values and consumer capabilities. Only the selected
        # unit and its unavailable reason belong in the visible form.
        mode=self.controls['discovery_cache_limit_mode'].value
        for unit,key in CACHE_LIMIT_FIELDS.items():
            visible=mode == unit
            self._cache_limit_fields[key].set_visibility(visible)
            note=self._cache_limit_notes.get(key)
            if note is not None:
                note.set_visibility(visible)

    async def run_metadata_export(self):
        await self.run_legacy_export(include_images=False)

    def _sync_backup_controls(self):
        busy = self.backup_busy or self._backup_picking
        available = self.create_backup is not None
        if self.backup_destination_input is not None:
            self.backup_destination_input.set_enabled(available and not busy)
        if self.backup_pick_button is not None:
            self.backup_pick_button.set_visibility(self.pick_backup_folder is not None)
            self.backup_pick_button.set_enabled(available and self.pick_backup_folder is not None and not busy)
        if self.backup_button is not None:
            self.backup_button.set_enabled(available and not busy)
        if self.backup_retry_folder_button is not None:
            self.backup_retry_folder_button.set_visibility(self.backup_failed)
            self.backup_retry_folder_button.set_enabled(available and not busy)
        self.backup_unavailable.set_text(self.backup_unavailable_reason or 'この起動では、バックアップできる設定や記録がありません。')
        self.backup_unavailable.set_visibility(not available and (self.startup_options is None or self._can_edit()))

    def _sync_export_controls(self):
        self.export_button.set_enabled(self.export_legacy is not None and not self.export_busy)
        self.export_metadata_button.set_enabled(
            not self.export_busy and (self.export_metadata is not None or self._missing_native_export_source()))
        self.export_unavailable.set_visibility(
            self.export_legacy is None and (self.startup_options is None or self._can_edit()))

    def _missing_native_export_source(self):
        # A dialog opened during startup can lose its callbacks on a
        # generation change. Keep its actions disabled until reconnected.
        return (self.startup_options is None and self.native_profile is not None and self._can_edit()
                and self.export_metadata is None and self.export_legacy is None)

    async def _pick_backup_destination(self):
        if not self._can_edit() or self.backup_busy or self._backup_picking or self.pick_backup_folder is None or self.create_backup is None:
            return None
        epoch = self._epoch
        generation = self._startup_generation
        self._backup_picking = True
        self._sync_backup_controls()
        try:
            selected = self.pick_backup_folder()
            if inspect.isawaitable(selected):
                selected = await selected
            if (not self._can_edit() or epoch != self._epoch or generation is not self._startup_generation
                    or selected is None or selected == ''):
                return None
            if not isinstance(selected, (str, Path)) or not Path(selected).is_absolute():
                self.backup_failed = True
                self.backup_message = '[失敗] 保存先には絶対パスのフォルダを選択してください。'
                if self.backup_status is not None:
                    self.backup_status.set_text(self.backup_message)
                    _set_status_alert(self.backup_status, True, normal_role='status')
                return None
            return Path(selected)
        except Exception:
            if not self.closed and self.opened and epoch == self._epoch:
                self.backup_failed = True
                self.backup_message = '[失敗] 保存先フォルダの選択を完了できませんでした。別の保存先を選び直してください。'
                if self.backup_status is not None:
                    self.backup_status.set_text(self.backup_message)
                    _set_status_alert(self.backup_status, True, normal_role='status')
            return None
        finally:
            self._backup_picking = False
            if not self.closed and self.opened and epoch == self._epoch:
                self._sync_backup_controls()

    async def choose_backup_folder(self):
        picked = await self._pick_backup_destination()
        if picked is None:
            return None
        self.backup_destination = str(picked)
        if self.backup_destination_input is not None:
            self.backup_destination_input.set_value(self.backup_destination)
        return picked

    async def reselect_backup_folder(self):
        if not self._can_edit() or self.create_backup is None or self.backup_busy or self._backup_picking:
            return None
        if self.pick_backup_folder is not None:
            picked = await self.choose_backup_folder()
            if picked is not None and not self.closed and self.opened:
                self.backup_failed = False
                self.backup_message = f'保存先: {picked}\n「バックアップを作成」を押してください。'
                if self.backup_notices is not None:
                    self.backup_notices.clear()
                if self.backup_status is not None:
                    self.backup_status.set_text(self.backup_message)
                    _set_status_alert(self.backup_status, False, normal_role='status')
                self._sync_backup_controls()
            return picked
        if self.backup_destination_input is not None:
            if self.backup_folder_details is not None:
                self.backup_folder_details.open()
            self.backup_destination_input.run_method('focus')
        return None

    async def run_data_backup(self):
        if not self._can_edit() or self.backup_busy or self._backup_picking or self.create_backup is None:
            return
        generation = self._startup_generation
        create_backup = self.create_backup
        destination = (self.backup_destination_input.value if self.backup_destination_input is not None
                       else self.backup_destination) or ''
        destination = destination.strip()
        if not destination and self.pick_backup_folder is not None:
            picked = await self.choose_backup_folder()
            if picked is None or not self._can_edit() or generation is not self._startup_generation:
                return
            destination = str(picked)
        if not destination:
            self.backup_failed = True
            self.backup_message = '[失敗] バックアップを保存するフォルダを選んでください。'
            if self.backup_status is not None:
                self.backup_status.set_text(self.backup_message)
                _set_status_alert(self.backup_status, True, normal_role='status')
            self._sync_backup_controls()
            return

        epoch = self._epoch
        self.backup_destination = destination
        self.backup_busy = True
        self.backup_failed = False
        if self.backup_notices is not None:
            self.backup_notices.clear()
        self.backup_message = 'バックアップを作成し、ファイルを確認しています…'
        if self.backup_status is not None:
            self.backup_status.set_text(self.backup_message)
            _set_status_alert(self.backup_status, False, normal_role='status')
        self._sync_backup_controls()
        succeeded = False
        try:
            result = await asyncio.to_thread(create_backup, Path(destination))
            targets_text = '、'.join(
                f'{_BACKUP_ITEM_LABELS.get(cat.id, "その他の設定・履歴")}（{cat.file_count}件 / {format_bytes(cat.bytes)}）'
                for cat in result.categories
            )
            self.backup_message = (
                '[完了] バックアップを保存し、作成したファイルを確認しました。\n'
                f'保存先: {result.path}\n'
                f'保存した内容: {targets_text}\n'
                f'合計: {result.file_count}件 / {format_bytes(result.total_bytes)}\n'
                '画像ファイル本体とログイン情報は含みません。戻すときは「復元のしかた」を開いてください。'
            )
            self.backup_failed = False
            succeeded = True
        except LightweightBackupError as error:
            self.backup_failed = True
            cleanup_note = (
                '\n作成途中のフォルダが残りました。復元には使わないでください。'
                if error.cleanup_failed else ''
            )
            reason = _BACKUP_FAILURE_LABELS.get(error.code, 'バックアップを作成できませんでした。保存先を確認してください。')
            self.backup_message = f'[失敗] {reason}{cleanup_note}'
        except Exception:
            self.backup_failed = True
            self.backup_message = '[失敗] バックアップを作成できませんでした。書き込みできるか、空き容量があるか確認してください。'
        finally:
            self.backup_busy = False
            if not self.closed:
                notices = (self.backup_notices
                           if self.opened and self._epoch == epoch and self.backup_notices is not None
                           and not self.backup_notices.is_deleted else None)
                return_focus = None
                if notices is not None:
                    self.backup_status.set_text(self.backup_message)
                    _set_status_alert(self.backup_status, self.backup_failed, normal_role='status')
                    self._sync_backup_controls()
                    return_focus = (self.backup_retry_folder_button if self.backup_failed
                                    else self.backup_button)
                with self.dialog:
                    if succeeded:
                        notify_action('バックアップを保存しました。', type='positive')
                    else:
                        result_notice = notify_action(
                            'バックアップを作成できませんでした。表示された理由を確認してください。',
                            type='negative', within_dialog=notices, return_focus=return_focus)
                        if notices is not None:
                            alert, _, _ = result_notice
                            ui.run_javascript(
                                f"document.getElementById('{alert.html_id}')?.scrollIntoView({{block:'nearest'}})")

    async def run_legacy_export(self, *, include_images=True):
        """Use one in-flight export per view for both archive choices."""
        export = self.export_legacy if include_images else self.export_metadata
        if not self._can_edit() or self.export_busy:
            return
        if export is None and (include_images or not self._missing_native_export_source()):
            return
        self.export_busy=True
        self.export_notices.clear()
        self.export_message='エクスポート中…'
        self.export_button.set_enabled(False)
        self.export_metadata_button.set_enabled(False)
        self.export_status.set_text(self.export_message)
        succeeded=False
        cleanup_warning=False
        try:
            if export is None:
                raise LegacyMetadataExportError("データベースファイルが見つかりません（db_path=''）")
            result=await asyncio.to_thread(export)
            cleanup_warning=bool(getattr(result,'cleanup_warning',False))
            prefix='[完了・一時フォルダーの後始末要確認]' if cleanup_warning else '[完了]'
            contents = 'データベース・メタデータ・画像フォルダー' if include_images else 'データベース・メタデータのみ'
            self.export_message=f'{prefix} {result.path}（{contents}、作品 {result.works} 件）'
            succeeded=True
        except LegacyMetadataExportError as error:
            # A typed bounded reason from our own validator, never raw secret
            # SQLite contents or an arbitrary exception stack.
            self.export_message='[失敗] '+str(error)
        except Exception:
            self.export_message='[失敗] エクスポートを完了できませんでした。参照元と保存先を確認してください。'
        finally:
            self.export_busy=False
            if not self.closed:
                notices = self.export_notices if self.opened and not self.export_notices.is_deleted else None
                return_focus = None
                if notices is not None:
                    self._sync_export_controls()
                    self.export_status.set_text(self.export_message)
                    return_focus = (self.export_button if include_images and self.export_images.value
                                    else self.export_metadata_button)
                with self.dialog:
                    if cleanup_warning:
                        notify_action('エクスポートは完了しましたが、一時フォルダーを確認してください。',
                                      type='warning', important=True, within_dialog=notices, return_focus=return_focus)
                    elif succeeded:
                        notify_action('エクスポートが完了しました。', type='positive')
                    else:
                        result_notice = notify_action('エクスポートに失敗しました。', type='negative',
                                                      within_dialog=notices, return_focus=return_focus)
                        if notices is not None:
                            alert, _, _ = result_notice
                            ui.run_javascript(
                                f"document.getElementById('{alert.html_id}')?.scrollIntoView({{block:'nearest'}})")

    def clear_external_viewer(self):
        if (not self._can_edit() or 'external_viewer_path' not in self.enabled_keys
                or 'external_viewer_path' not in self.controls):
            return
        self.controls['external_viewer_path'].set_value('')

    async def choose_external_viewer(self):
        if (not self._can_edit() or self.pick_external_viewer is None
                or self._external_viewer_picking or 'external_viewer_path' not in self.enabled_keys
                or 'external_viewer_path' not in self.controls):
            return
        epoch = self._epoch
        generation = self._startup_generation
        self._external_viewer_picking = True
        if self.external_viewer_pick_button is not None:
            self.external_viewer_pick_button.set_enabled(False)
        try:
            selected = self.pick_external_viewer()
            if inspect.isawaitable(selected):
                selected = await selected
            if (self._can_edit() and generation is self._startup_generation and epoch == self._epoch
                    and selected is not None and str(selected)):
                self.controls['external_viewer_path'].set_value(str(selected))
        except Exception:
            if not self.closed and self.opened and epoch == self._epoch:
                self.status.set_text('外部ビューアの選択を完了できませんでした。')
        finally:
            if not self.closed and self.opened and epoch == self._epoch:
                self._external_viewer_picking = False
                if self.external_viewer_pick_button is not None:
                    self.external_viewer_pick_button.set_enabled(self._can_edit() and 'external_viewer_path' in self.enabled_keys)

    def pending_changes(self):
        if self.snapshot is None:
            return {}
        values = dict(self._carried_values)
        for key in self.enabled_keys:
            raw = self.controls[key].value
            values[key] = (raw or '').strip() if key == 'external_viewer_path' else raw
        if self.tagger is not None:
            values.update(local_tagger_path=self.tagger_path.value or '',
                          local_tagger_enabled='1' if self.tagger_enabled.value else '0',
                          local_saved_tag_backfill_enabled='1' if self.saved_tag_backfill.value else '0')
        return {key: value for key, value in values.items() if value != self.snapshot.values[key]}

    def _can_edit(self):
        return (self.opened and not self.closed and
                (self.startup_permission is None or (self._startup_generation is not None
                 and self.startup_permission() is self._startup_generation)))

    def _clear_startup_options(self):
        if not self._installed_options:
            return
        if self.native_profile is not None:
            self.native_profile.deactivate()
        if self.following_sync is not None:
            self.following_sync.deactivate()
        if self.learning_reset is not None:
            self.learning_reset.close()
            self.learning_reset = None
        self._close_visual_controls()
        for name in ('_similarity_timer', '_tagger_timer', '_tagger_verify_timer'):
            timer = getattr(self, name)
            if timer is not None:
                timer.cancel()
                setattr(self, name, None)
        self._tagger_verifying = 0
        self._tagger_pending = False
        self._tagger_verification_failed = False
        for name in self._installed_options:
            setattr(self, name, None)
        self._installed_options = ()
        self.store = self._startup_snapshot_store
        self._startup_sections.clear()
        self._similarity_settings.clear()

    def _sync_startup_options(self):
        if self._can_edit():
            with self._startup_sections:
                options = self.startup_options()
                for name, value in options.items():
                    setattr(self, name, value)
                self._installed_options = tuple(options)
                if self.novel_notice:
                    ui.label(self.novel_notice).classes('pv-field-hint').props(
                        'data-testid=preferences-novel-notice role=status')
                self._build_profile_settings()
                self._build_automation_group()
                self._build_learning_settings(self._epoch)
                self._build_tagger_settings(self._epoch)
                if self.tagger is not None:
                    for key, control in (('local_tagger_path', self.tagger_path),
                                         ('local_tagger_enabled', self.tagger_enabled),
                                         ('local_saved_tag_backfill_enabled', self.saved_tag_backfill)):
                        if key in self._carried_values:
                            value = self._carried_values[key]
                            control.set_value(value if key == 'local_tagger_path' else value == '1')
                if self.visual_service is not None:
                    self._build_visual_group()
            if self.native_profile is not None:
                self.native_profile.on_conflict = lambda: self.reload_button.set_visibility(True)
                if self._startup_profile_draft is not None:
                    self.native_profile.restore_draft(self._startup_profile_draft)
                    self._startup_profile_draft = None
            with self._similarity_settings:
                self._build_similarity_settings()
        self._extension_settings.clear()
        with self._extension_settings:
            self._build_extension_settings()
        self._sync_backup_controls()
        self._sync_export_controls()
        self.external_viewer_pick_button.set_visibility(self.pick_external_viewer is not None)
        self.external_viewer_pick_button.set_enabled('external_viewer_path' in self.enabled_keys)
        self.clear_cache_button.set_enabled(self.clear_cache is not None)

    def sync_startup_editing(self, generation, *, store, enabled_keys, reason):
        """Update this dialog's existing controls after re-reading the live settings."""
        if not self.opened or self.closed or (generation is not None and self._startup_generation is generation):
            return
        if self._startup_generation is not None:
            self._carried_values = self.pending_changes()
            if self._carried_values and self._startup_draft_base is None:
                self._startup_draft_base = self.snapshot
            if self.native_profile is not None:
                self._startup_profile_draft = self.native_profile.capture_draft()
        had_options = bool(self._installed_options)
        self._clear_startup_options()
        self._startup_generation = None
        self.enabled_keys = frozenset()
        if generation is not None and self.snapshot is not None:
            try:
                latest = store.snapshot()
            except Exception:
                reason = '設定を読み込めません。保存は行いません。'
            else:
                base = self._startup_draft_base or self.snapshot
                conflicted_revision = (self._expected_revision if self._expected_revision != self.snapshot.revision
                                       else None)
                conflict = conflicted_revision is not None or any(
                    base.values[key] != latest.values[key] and self._carried_values[key] != latest.values[key]
                    for key in self._carried_values)
                self.snapshot = latest
                if conflict:
                    self._expected_revision = base.revision if conflicted_revision is None else conflicted_revision
                    self.reload_button.set_visibility(True)
                    self.status.set_text('別の画面で設定が変わりました。入力を確認して再読込してください。')
                else:
                    self._expected_revision = latest.revision
                self.store = store
                self.enabled_keys = frozenset(enabled_keys) & self.controls.keys()
                if self.pixiv_actions_mode != 'preferences':
                    self.enabled_keys -= {'pixiv_actions_enabled'}
                for key, control in self.controls.items():
                    if key != 'pixiv_actions_enabled' or self.pixiv_actions_mode == 'preferences':
                        value = self._carried_values.get(key, latest.values[key])
                        if key == 'download_interval':
                            labels = KEY_CHOICE_LABELS.get(key, {})
                            control.set_options({v: labels.get(v, CHOICE_LABELS.get(v, v))
                                                 for v in download_interval_choices(value)})
                        control.set_value(value)
                self._startup_generation = generation
                if self.startup_options is not None:
                    self._sync_startup_options()
                reason = '保存作品の確認が終わりました。このまま設定を変更できます'
        if had_options and self._startup_generation is None:
            self._sync_startup_options()
        for key, control in self.controls.items():
            control.set_enabled(key in self.enabled_keys)
        if self.external_viewer_clear_button is not None:
            self.external_viewer_clear_button.set_enabled(
                'external_viewer_path' in self.enabled_keys and bool(self.controls['external_viewer_path'].value))
        self.readonly_reason_label.set_text(reason)

    def save(self):
        if not self._can_edit() or self.snapshot is None:
            return False
        changes = self.pending_changes()
        editable = self.enabled_keys
        if self.tagger is not None:
            editable = editable | {'local_tagger_enabled', 'local_tagger_path', 'local_saved_tag_backfill_enabled'}
        if self.startup_permission is not None and self.readonly_reason and changes.keys() - editable:
            return False
        try:
            snapshot = self.store.update(changes, expected_revision=self._expected_revision)
        except PreferencesConflict as exc:
            self.reload_button.set_visibility(True)
            self.status.set_text(str(exc))
            return False
        except PreferencesError as exc:
            self.status.set_text(str(exc))
            return False
        except Exception:
            self.status.set_text('設定を保存できません。入力を保持しています。')
            return False
        self.snapshot = snapshot
        self._expected_revision = snapshot.revision
        self._carried_values.clear()
        self._startup_draft_base = None
        self._pending_apply.update(changes)
        tagger_keys = {'local_tagger_path', 'local_tagger_enabled'}
        if self.tagger is not None and tagger_keys.intersection(changes):
            self._tagger_pending = True
            self._display_tagger_status('検証中')
            ui.timer(0.1, lambda: self._verify_tagger(self._epoch), once=True)
        try:
            if self.on_change and self._pending_apply:
                self.on_change(snapshot)
            if self.on_tagger_change and tagger_keys.intersection(self._pending_apply):
                self.on_tagger_change()
        except Exception:
            self.status.set_text('設定は保存されましたが、適用を確認できません。もう一度閉じてください。')
            return False
        self._pending_apply.clear()
        self.status.set_text('設定を保存しました。' if changes else '設定の変更はありません。')
        return True

    def _clear_cache(self,epoch):
        if not self._can_edit() or epoch!=self._epoch or self.clear_cache is None:return
        try:
            count = self.clear_cache()
            self.status.set_text(f'キャッシュを削除しました ({count}件)' if count else 'キャッシュはありませんでした。')
        except Exception:
            self.status.set_text('画像キャッシュを削除できません。')

    def _uri_prompt(self):
        if not self._can_edit() or self.desktop is None: return
        epoch=self._epoch
        generation = self._startup_generation
        with managed_dialog(return_focus=self.uri_button).props('data-testid=preferences-uri-dialog aria-label=ブラウザ拡張機能の自動連携') as dialog, dialog_card(
                'ブラウザ拡張機能の自動連携', classes='pv-settings-modal',
                subtitle='Windowsのユーザー設定にpixivvault URLスキームを登録します。解除すると登録前の状態に戻ります。'):

            result=ui.label('').props('role=status')
            def apply(enabled):
                if not self._can_edit() or epoch != self._epoch or generation is not self._startup_generation:
                    return
                try:
                    self.desktop.set_uri_registration(enabled,confirmed=True)
                    result.set_text('有効にしました。' if enabled else '登録前の自動起動設定に戻しました。')
                except Exception:
                    result.set_text('登録状態を変更できません。')
                self._refresh_uri_status()
            with dialog_actions():
                secondary_button('キャンセル', dialog.close).props('data-autofocus')
                secondary_button('無効にする', lambda:apply(False))
                primary_button('有効にする', lambda:apply(True))
        dialog.on('hide', dialog.delete)
        dialog.open()

    def capture_draft(self):
        return self._expected_revision, self.pending_changes()

    def restore_draft(self, draft, *, profile_draft=None):
        if profile_draft is not None:
            if self.native_profile is not None:
                self.native_profile.restore_draft(profile_draft)
            elif self.startup_options is not None:
                self._startup_profile_draft = profile_draft
        revision, changes = draft
        if self.snapshot is None or not changes:
            return
        self._carried_values.update(changes)
        for key, value in changes.items():
            if key in self.controls:
                self.controls[key].value = value
            elif self.tagger is not None and key == 'local_tagger_path':
                self.tagger_path.value = value
            elif self.tagger is not None and key == 'local_tagger_enabled':
                self.tagger_enabled.value = value == '1'
            elif self.tagger is not None and key == 'local_saved_tag_backfill_enabled':
                self.saved_tag_backfill.value = value == '1'
        if self.snapshot.revision != revision:
            self._expected_revision = revision
            self.reload_button.set_visibility(True)
            self.status.set_text('別の画面で設定が変わりました。入力を確認して再読込してください。')

    @background_tasks.await_on_shutdown
    async def finish_from_ui(self):
        await self.finish_editing()

    async def finish_editing(self):
        if (self.closed or not self.opened or self._finishing or self.export_busy
                or self.backup_busy or self._backup_picking
                or self._visual_confirm is not None
                or (self.learning_reset is not None and self.learning_reset.busy)):
            return
        if self.native_profile is not None and self.native_profile.editing_busy:
            return
        if (self.pending_changes() or self._pending_apply) and not self.save():
            return
        self._finishing = True
        try:
            if self.native_profile is None or await self.native_profile.finish_editing():
                if not self.closed:
                    self._dismiss()
        finally:
            self._finishing = False

    def _on_dialog_key(self, event):
        if (self.opened and not self.closed and not self.export_busy
                and not self.backup_busy and not self._backup_picking
                and self._visual_confirm is None and event.args == {'key': 'Escape'}):
            if self.native_profile is None:
                self.close_dialog()
            else:
                return self.finish_from_ui()

    def _refresh_similarity_status(self):
        from .similar_view import SimilarView
        try:
            status=self.similarity_status()
            phase = status.get('phase')
            lines = []
            if status.get('started') is False:
                if status.get('auto'):
                    lines.append('まだ推論していません（ダウンロードすると自動で始まります）')
            elif phase in SimilarView.PHASE_LABELS:
                # These counters span scans. They are not library totals or per-page retry counts.
                lines.append(f"絵柄・構図: {SimilarView.PHASE_LABELS[phase]}（今回の累計: "
                             f"解析済み {SimilarView._display_number(status, 'indexed')} ページ ／ "
                             f"エラー {SimilarView._display_number(status, 'errors')} 件）")
            if status.get('auto') is False:
                lines.append('自動実行は OFF です。' + ('手動で推論を実行中です' if phase == 'running'
                                                      else '『いま推論する』で手動実行できます'))
            reason=SimilarView.STOP_REASONS.get(status.get('last_stopped_reason'))
            if reason and phase == 'failed':
                lines.append(reason)
            elif reason and status.get('auto') is True:
                lines.append(f'前回は次の理由で止まりました: {reason}。ダウンロードのたびに再挑戦しています')
            elif reason:
                lines.append(f'前回は次の理由で止まりました: {reason}。『いま推論する』で再開できます')
            self.similarity_status_label.set_text('\n'.join(lines))
            self.similarity_resume_button.set_enabled(self.resume_similarity is not None)
        except Exception:
            self.similarity_status_label.set_text('推論の状態を確認できません。')
            self.similarity_resume_button.set_enabled(False)

    def _resume_similarity(self):
        if self._can_edit() and self.resume_similarity is not None:
            self.resume_similarity()
            self._refresh_similarity_status()

    def close_dialog(self):
        if not self.closed and (self.backup_busy or self._backup_picking):
            return
        if (not self.closed and self.opened and (self.pending_changes() or self._pending_apply)
                and not self.save()):
            return
        self._dismiss()

    def _dismiss(self):
        self.opened=False
        self._clear_startup_options()
        if self.learning_reset is not None:
            self.learning_reset.dialog.close()
        self._close_visual_controls()
        if self._tagger_timer is not None:
            self._tagger_timer.cancel()
            self._tagger_timer=None
        if self._similarity_timer is not None:
            self._similarity_timer.cancel()
            self._similarity_timer=None
        self._epoch+=1
        if self.native_profile is not None:
            self.native_profile.deactivate()
        if self.following_sync is not None:
            self.following_sync.deactivate()
        self.dialog.close()

    def close(self):
        self.closed=True
        self.close_dialog()
        if self.learning_reset is not None:
            self.learning_reset.close()
        if self.following_sync is not None:
            self.following_sync.close()
