"""既存のナビゲーションを維持する、ページ単位のデモシェル。"""

import asyncio
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from nicegui import app, ui

from ..crash_evidence import record_startup_phase
from .management_dialog import dismiss_focus_js, install_focus_recovery, managed_dialog

from ..account_scope import AccountMismatch, AccountScope, observed_account
from ..services import ApplicationServices, get_services
from .action_controls import control_tooltip, dialog_actions, dialog_card, notify_action, secondary_button
from .gallery import GalleryView
from .grid_layout import MAX_COLUMNS
from .view_host import ViewHost
from ..auth_status import (BLUE as AUTH_BLUE, CHECKING_TEXT as AUTH_CHECKING_TEXT, GREEN as AUTH_GREEN,
                           RED as AUTH_RED, YELLOW as AUTH_YELLOW)
from .theme import CSS, TOKENS
from ..startup_tab import STARTUP_TAB_ORDER, TAB_INITIAL, shell_tab_key
from .. import test_owner_runtime
from ..db_status import db_status

from .automation_dialog import AutomationDialog, PROCESSES
from .navigation_labels import PERSONAL_RANKING_LABEL

_NAV_SCRIPT = Path(__file__).with_name('navigation.js').read_text(encoding='utf-8')
_SNAPSHOT_SCRIPT = Path(__file__).with_name('element_snapshots.js').read_text(encoding='utf-8')

NAVIGATION = (
    ("download", "ダウンロード"), ("queue", "キュー"), ("failed", "失敗リスト"),
    ("dedup", "重複整理"), ("learning", "学習"), ("ranking", "ランキング"),
    ("personal", PERSONAL_RANKING_LABEL), ("library", "ライブラリ"),
    ("bookmarks", "マイブックマーク"), ("recommend", "おすすめ"),
)
# 元 gui.py:87-118 のアイコン表（DOWNLOAD/QUEUE/REPORT_PROBLEM/CONTENT_COPY/EXPLORE/LEADERBOARD/
# PHOTO_LIBRARY/RECOMMEND）。元に無い 3 タブは近い意味の Material アイコン。
# 「直近のバックアップ」(history) は元どおりタブにせず、ヘッダー右端の history ボタンから開く。
TAB_ICONS = {
    "download": "download", "queue": "queue", "failed": "report_problem", "dedup": "content_copy",
    "learning": "explore", "ranking": "leaderboard", "personal": "military_tech",
    "library": "photo_library", "bookmarks": "bookmarks", "recommend": "recommend",
}
NAVIGATION_DESCRIPTIONS = {
    'queue': '受付済みの取得と進捗を確認',
    'failed': '失敗した取得と再試行を確認',
    'learning': '作品を判定して好みを学習',
}
AVAILABLE_TABS = {key for key, _ in NAVIGATION} | {"history", "scheduler", "metadata"}
_DEFERRED_STARTUP_TABS = {shell_tab_key(key) for key in STARTUP_TAB_ORDER} | {"bookmarks"}


def cookie_banner_second_line(status):
    """受信が実際に動いているときだけ、元の『自動的に連携されます』を言う。"""
    if status == 'running':
        return 'ブラウザでPixivを開くだけで自動的に連携されます。'
    reason = {'in_use': '他のアプリがポートを使用中です。',
              'setting_off': '拡張機能の受信が設定で停止中です。'}.get(status, '拡張機能の受信が動いていません。')
    return reason + '自動連携は使えません。設定からcookies.txtを選んでください。'


class DemoShell:
    def __init__(self, services: ApplicationServices, *, track_client=True) -> None:
        self.services = services
        self._startup = getattr(services, "media_startup", None)
        self.multiple_media = sum(owner is not None for owner in (
            services.managed_downloads, services.novel_jobs, services.ugoira)) > 1
        media_read = getattr(services, 'saved_library_media', None)
        self.saved_media_kinds = media_read() if callable(media_read) else tuple(
            kind for kind, owner in (('illustration', services.managed_downloads),
                                      ('novel', services.novel_jobs), ('ugoira', services.ugoira))
            if owner is not None)
        self.client = ui.context.client
        self.active_tab = "ranking"
        self._startup_navigation = False
        self.backup_view = None
        self.learning = None
        self.library = None
        self.bookmarks_host = None
        self._startup_bookmarks_host = None
        self._startup_bookmarks_timer = None
        self._startup_bookmarks_version = None
        self._startup_bookmarks_partial = False
        self._startup_bookmark_restore_scope = None
        self.failed_records = None
        self.duplicate_view = None
        self.recommend_view = None
        self.personal_view = None
        self.preferences_view = None
        self._startup_preferences_view = None
        self.profile_view = None
        self.get_recovery_view = None
        self.request_status_view = None
        self.following_view = None
        self.job_views = {}
        store = getattr(services, "preferences", None)
        try:
            self.card_size = store.snapshot().values["grid_card_size_mode"] if store is not None else "large"
        except Exception:
            self.card_size = "large"
        self.closed = False
        self._syncing_borrow=False
        self.borrow_switch=None
        self._borrow_timer=None
        self.borrow_dialog=None
        self.buttons: dict[str, ui.button] = {}
        self.auth_label = None
        self.cookie_banner = None
        self._auth_unsubscribe = None
        self._followup_unsubscribe = None
        self.account_switch_dialog = None
        self._banner_dismissed = False
        owner = getattr(services, 'ugoira', None)
        self._ugoira_notified = {(job.job_id, job.attempt) for job in owner.jobs.snapshot()
                                  if job.state in ('done', 'stopped', 'error')} if owner is not None else set()
        self._ugoira_timer = ui.timer(2, self._notify_ugoira_fallback) if owner is not None else None
        self.view_history_button = None
        self.view_history = None
        self._view_delete_handlers = None
        if track_client:
            self.client.on_delete(self.close)
        else:
            self._view_delete_handlers = set()
            self.client.pixivvault_view_delete_handlers = self._view_delete_handlers
        ui.add_css(CSS)
        ui.colors(primary=TOKENS["accent"])
        self.dark_mode = ui.dark_mode(True)
        install_focus_recovery(self.client)
        ui.add_head_html(f"<script>{_NAV_SCRIPT}</script>")
        ui.add_body_html(f'<script type="module">{_SNAPSHOT_SCRIPT}</script>')
        with ui.column().classes("pv-shell") as self.root:
            # 元 gui.py:6126 db_status_banner: ヘッダーより上、最上段に常時表示。
            self._build_db_banner()
            with ui.element("div").classes("pv-shell-chrome"):
                with ui.element("div").classes("pv-header"):
                    with ui.column().classes("pv-header-main"):
                        ui.label("PixivVault").classes("pv-title").props("role=heading aria-level=1 data-pv-focus-heading")
                        # 元 gui.py login_status_text: ロゴの直下に常時表示。
                        if getattr(services, 'native_profile', None) is not None:
                            self.auth_label = ui.label(AUTH_CHECKING_TEXT).classes('pv-auth').props(
                                'role=status aria-live=polite data-testid=auth-status data-tone=primary')
                        # 元 gui.py app_connection_row の「アプリ: 接続中…」は iOS 連携の接続状態。iOS 連携は作らないため表示ごと除外（2026-11-20 本人指示）。「API切り替え」は残す。
                        with ui.row().classes('pv-conn-row items-center'):
                            from .request_status_view import RequestStatusView
                            from .shared_get_recovery_view import SharedGetRecoveryView, shared_get_scope
                            if getattr(services,'external_vault',None) is not None:
                                gate=getattr(services,'premium_authorization',None)
                                if gate is not None:
                                    from .premium_gate_view import PremiumGateDialog,DEFAULT_UID_PATH
                                    self.borrow_dialog=PremiumGateDialog(gate,on_change=self.sync_borrow,
                                        default_uid_path=getattr(services,'default_uid_path',DEFAULT_UID_PATH))
                                    self.borrow_dialog.add_clear_saved_control()
                                    # Original gui.py:859: an opened vault takes the fixed UID file at start.
                                    self._reflect_uid_once(self.borrow_dialog)
                                self.borrow_switch=ui.switch('API切り替え',on_change=self._borrow_switch_changed).props(
                                    'dense data-testid=premium-borrow-toggle')
                                # .props の文字列は全角括弧を含む値を捨てる（Props.parse）。完全な値を直接代入する。
                                self.borrow_switch.props['aria-label'] = '借用プレミアム（API切り替え）'
                                with self.borrow_switch:ui.tooltip('借用プレミアム')
                                self._borrow_timer=ui.timer(1,self.sync_borrow)
                                self.sync_borrow()
                            else:
                                self.borrow_switch=ui.switch('API切り替え',value=False).props(
                                    'dense data-testid=premium-borrow-toggle')
                                self.borrow_switch.props['aria-label'] = '借用プレミアム（API切り替え）'
                                self.borrow_switch.disable()
                                with self.borrow_switch:ui.tooltip('借用プレミアムの保管庫を利用できません。')
                            shared = shared_get_scope(services)
                            if shared is not None:
                                profile = getattr(services, 'native_profile', None)
                                self.get_recovery_view = SharedGetRecoveryView(
                                    shared, getattr(profile, 'recovered_401', None),
                                    can_check_auth=getattr(profile, 'can_check_auth_recovery', False),
                                    request_policy=getattr(services, '_request_retry', None))
                        policy=getattr(self.services,'_request_retry',None)
                        if policy is not None:
                            self.request_status_view = RequestStatusView(
                                policy, compact=True, shared_recovery_available=self.get_recovery_view is not None)
                            self.request_status_view.root.classes('pv-header-request-status')
                    # 元 gui.py:6125-6136 の右カラム: IconButton 6 個（バックアップ・閲覧履歴・保存フォルダー・テーマ・Pixiv・設定）。
                    with ui.element("div").classes("pv-header-actions"):
                        history = ui.button(icon='history', color=None, on_click=lambda _: self.show('history')).classes(
                            'pv-hbtn').props('flat round data-testid=tab-history aria-label=直近のバックアップ')
                        history_available = self._tab_available('history')
                        control_tooltip(
                            history, '直近のバックアップ' if history_available or self._starting() else 'この起動設定では利用できません')
                        history.props['aria-label'] = '直近のバックアップ'
                        history.set_enabled(history_available)
                        self.buttons['history'] = history
                        self.view_history_button = ui.button(icon='visibility', color=None,
                                                             on_click=self.open_view_history).classes('pv-hbtn').props(
                            'flat round data-testid=view-history-open aria-label=閲覧履歴')
                        with self.view_history_button:
                            self.view_history_badge = ui.badge('').props('floating color=primary')
                            self.view_history_badge.set_visibility(False)
                        self.view_history_tooltip = control_tooltip(self.view_history_button, '閲覧履歴')
                        from .saved_folder_button import SavedFolderButton
                        self.saved_folder_button = SavedFolderButton(services)
                        self.saved_folder_button.button.classes('pv-hbtn').props('round')
                        self.theme_button = ui.button(icon='light_mode', color=None, on_click=self.toggle_theme).classes(
                            'pv-hbtn').props('flat round data-testid=theme-toggle aria-label=ライトモードへ切り替え')
                        self.theme_tooltip = control_tooltip(self.theme_button, 'ライトモードへ切り替え')
                        self.pixiv_home = ui.link('', 'https://www.pixiv.net/', new_tab=True).classes('pv-hbtn').props(
                            'data-testid=pixiv-home-link aria-label=ブラウザでPixivを開く')
                        self.pixiv_home.on('click', self._log_pixiv_open)
                        with self.pixiv_home:
                            ui.icon('public')
                        control_tooltip(self.pixiv_home, 'ブラウザで Pixiv を開く (ログイン状態確認・自動連携)')
                        self.pixiv_home.props['aria-label'] = 'ブラウザでPixivを開く'
                        # NiceGUI's .props parser treats whitespace as a separator:
                        # ``rel=noopener noreferrer`` serializes only ``noopener``.
                        # Assign the complete HTML rel value as one property instead.
                        self.pixiv_home.props['rel'] = 'noopener noreferrer'
                        settings = ui.button(icon='settings', color=None, on_click=self.open_preferences).classes(
                            'pv-hbtn').props('flat round data-testid=preferences-open aria-label=設定')
                        control_tooltip(settings, '設定')
                        settings.set_enabled(self._preferences_available())
                        automation = ui.button(icon='autorenew', color=None,
                                               on_click=lambda: self.automation.open()).classes(
                            'pv-hbtn pv-hit28').props(
                            'flat round data-testid=automation-open aria-haspopup=dialog aria-label=自動処理…')
                        self.automation = AutomationDialog(self, automation, settings)
                        self.automation.build_status()
                if self.auth_label is not None:
                    self._build_cookie_banner()
                with ui.element('div').classes('pv-nav-region').props('data-pv-navigation'):
                    with ui.element('button').classes('pv-nav-toggle pv-hit28 pv-focus-ring').props(
                            'type=button aria-expanded=false data-testid=nav-toggle') as self.nav_toggle:
                        self.nav_current = ui.label('')
                        ui.label('画面一覧を開く').props('data-nav-action')
                        ui.icon('expand_more')
                    with ui.element("nav").classes("pv-nav").props("aria-label=メインナビゲーション") as nav:
                        self.nav_toggle.props['aria-controls'] = nav.html_id
                        for key, label in NAVIGATION:
                            available = self._tab_available(key)
                            button = ui.button(label, icon=TAB_ICONS[key], color=None,
                                               on_click=lambda _, tab=key: self._select_navigation(tab))
                            button.classes("pv-tab pv-hit28").props(f"flat no-caps data-testid=tab-{key}")
                            button.set_enabled(available)
                            if not available and not self._starting():
                                button.tooltip("この起動設定では利用できません")
                            elif key in NAVIGATION_DESCRIPTIONS:
                                description = NAVIGATION_DESCRIPTIONS[key]
                                button.props['aria-description'] = description
                                button.tooltip(description)
                            self.buttons[key] = button
            with ViewHost().classes("pv-content w-full") as self.content:
                if services.ranking_source is not None or getattr(services, 'native_profile', None) is not None:
                    from .ranking_view import RankingView
                    self.gallery = RankingView(services, card_size=self.card_size, on_size_change=self.change_card_size)
                else:
                    self.gallery = GalleryView(services, card_size=self.card_size, on_size_change=self.change_card_size)
            # 閲覧履歴（元 gui.py の閲覧履歴ボタン）は学習タブを開かずに、起動時から件数を出してダイアログを開く。
            if self._starting():
                self.view_history_button.disable()
                automation.disable()
                self._startup_notice = ui.label('保存作品とうごイラを確認中です。作者の検索・選択ができます。').props(
                    'role=status data-testid=startup-check')
                self.client.on_connect(self._finish_startup)
            else:
                self._build_view_history()
                if self._startup is not None and not getattr(self._startup, 'background_done', True):
                    self._startup_notice = ui.label('保存作品とうごイラを確認中です。').props(
                        'role=status data-testid=startup-check')
                    self.client.on_connect(self._watch_startup_background)
        self._attach_auth_status()
        self._visual_timer = (ui.timer(1.0, self._sync_visual_preference)
                              if getattr(services, 'visual_preference_available', False) else None)
        # 起動直後のタブは元 TAB_INITIAL（ダウンロード）。--tab で変えられる。
        # ランキングは開いたときに初回取得する（元 on_tab_open）ので、先に有効化しない。
        initial = getattr(services, 'startup_tab', None) or shell_tab_key(TAB_INITIAL)
        # Download and read-only bookmarks are responsive during Native
        # media recovery. Preserve the other configured destinations.
        default_tab = shell_tab_key(TAB_INITIAL)
        self._deferred_startup_tab = (
            initial if self._starting() and initial != default_tab
            and initial in _DEFERRED_STARTUP_TABS and not self._tab_available(initial) else None
        )
        if initial in PROCESSES or not self._tab_available(initial):
            initial = shell_tab_key(TAB_INITIAL)
        if initial != 'ranking':
            self._update_tabs()
            self._show_startup_tab(initial)
        else:
            self.gallery.set_viewer_active(True)
            self._update_tabs()
        explicit = getattr(services, 'startup_automation', None)
        if explicit in PROCESSES:
            self.automation.open(explicit)
        if not self._starting() and getattr(services, 'preferences', None) is not None:
            ui.timer(0, self.automation.show_hint, once=True)

    def _starting(self):
        return self._startup is not None and not self._startup.ready

    async def _finish_startup(self):
        startup = self._startup
        if (self.closed or self.services.closing or self._startup_notice.is_deleted
                or getattr(self.services, 'media_startup', startup) is not startup):
            return
        startup.start(self.services)
        await startup.drain()
        if (self.closed or self.services.closing or self._startup_notice.is_deleted
                or getattr(self.services, 'media_startup', startup) is not startup):
            return
        if not self._startup.ready:
            self._startup_notice.set_text('保存データを確認できませんでした。保存先を確認して再起動してください。')
            DemoShell._sync_startup_preferences(self)
            return
        if getattr(self._startup, 'background_done', True):
            self._startup_notice.delete()
            record_startup_phase('startup_notice_cleared')
        else:
            self._startup_notice.set_text('保存作品とうごイラを確認中です。')
        self._cookie_help.set_text(self._cookie_banner_text())
        with self.root:
            self._build_view_history()
        self.view_history_button.enable()
        if self._preferences_available():
            self.automation.settings_button.enable()
        self.automation.button.enable()
        for key, button in self.buttons.items():
            button.set_enabled(self._tab_available(key))
        download = self.job_views.get('download')
        if download is not None:
            download.finish_startup()
        if getattr(self, '_startup_bookmarks_host', None) is not None:
            query = self._startup_bookmarks_host.state.query
            self._close_startup_bookmarks()
            if self.active_tab == 'bookmarks':
                with self.content:
                    self._ensure_bookmarks_host()
                    self.bookmarks_host.set_active(True)
                    if query:
                        self.bookmarks_host.bookmarks.search_input.set_value(query)
        deferred_tab = self._deferred_startup_tab
        self._deferred_startup_tab = None
        if (deferred_tab is not None and self.active_tab == shell_tab_key(TAB_INITIAL)
                and self._tab_available(deferred_tab)):
            self._show_startup_tab(deferred_tab)
        self.automation.show_hint()
        DemoShell._sync_startup_preferences(self)
        if not getattr(self._startup, 'background_done', True):
            await self._watch_startup_background()

    async def _watch_startup_background(self):
        startup = self._startup
        try:
            await startup.drain(include_background=True)
        except asyncio.CancelledError:
            if not startup.background_cancelled or self.services.closing:
                raise
        if (self.closed or self.services.closing or self._startup_notice.is_deleted
                or getattr(self.services, 'media_startup', startup) is not startup):
            return
        if not self._startup.ready:
            self._startup_notice.set_text('保存データを確認できませんでした。保存先を確認して再起動してください。')
            self.view_history_button.disable()
            self.automation.button.disable()
            self.automation.settings_button.set_enabled(self._preferences_available())
            history = getattr(self, 'view_history', None)
            if history is not None:
                history.forget_resume()
                history.viewer.close_viewer(restore_focus=False)
                history.dialog.close()
            dialog = getattr(self.automation, 'dialog', None)
            if dialog is not None:
                dialog.close()
            for key, button in self.buttons.items():
                button.set_enabled(self._tab_available(key))
            DemoShell._sync_startup_preferences(self)
            if self.active_tab != 'download':
                self._show_startup_tab('download')
            return
        self._startup_notice.delete()
        record_startup_phase('startup_notice_cleared')
        DemoShell._sync_startup_preferences(self)
        # Registered display owners are the real children (including wrappers'
        # children), rather than shell attributes tied to one navigation shape.
        for view in tuple(getattr(self.services, '_explicit_save_views', ())):
            view.explicit_save_refreshed()
        record_startup_phase('startup_catalog_views_notified')
        download = getattr(self, 'job_views', {}).get('download')
        refresh_counts = getattr(download, 'refresh_counts_after_verification', None)
        if callable(refresh_counts):
            await refresh_counts()

    def _build_db_banner(self):
        production, text = db_status(self.services)
        isolated = test_owner_runtime.owner_root() is not None
        if production and not isolated:
            return
        if not production and getattr(self.services, 'pixiv_download_root', None) is None:
            tone = 'pv-db-isolated' if isolated else 'pv-db-passive'
            self.db_banner = ui.label(text).classes(f'pv-db-banner {tone}').props(
                'role=status data-testid=db-status-banner')
            return
        tone = 'pv-db-isolated' if isolated else 'pv-db-production'
        icon = 'science' if isolated else 'info'
        with ui.element('div').classes(f'pv-db-banner {tone}').props(
                'data-testid=db-status-banner') as self.db_banner:
            label, full_path = text.split(': ', 1)
            path = PureWindowsPath(full_path)
            compact = str(path) if len(str(path)) <= 48 else f'{path.anchor}…\\{path.name}'
            with ui.element('div').classes('pv-db-compact'):
                with ui.element('div').classes('min-w-0 flex items-center gap-1'):
                    ui.icon(icon).classes('shrink-0').props('aria-hidden=true')
                    compact_label = ui.label(f'{label}：{compact}').classes('truncate').props('role=status')
                    compact_label.props['title'] = text
                entry = ui.button('詳細', color=None).classes('pv-hit28 pv-focus-ring').props(
                    'flat dense no-caps aria-haspopup=dialog data-testid=db-warning-details')
                with managed_dialog(return_focus=entry).props('data-testid=db-warning-dialog') as dialog, dialog_card():
                    heading = '隔離試験の保存先' if isolated else '本番DBの使用と保存先'
                    title = ui.label(heading).classes('pv-dialog-title').props(
                        'role=heading aria-level=2 data-autofocus tabindex=-1')
                    dialog.props['aria-labelledby'] = title.html_id
                    with ui.row().classes('w-full items-start no-wrap gap-2'):
                        ui.icon(icon).classes('shrink-0').props('aria-hidden=true')
                        ui.label(text).classes('min-w-0 break-all')
                    with dialog_actions():
                        secondary_button('閉じる', dialog.close, testid='db-warning-close')
                entry.on_click(dialog.open)

    def _select_navigation(self, tab):
        self.show(tab)
        if self.client.has_socket_connection:
            self.client.run_javascript(f"""requestAnimationFrame(() => requestAnimationFrame(() =>
                window.pvNavigation?.focusPage(document.getElementById('{self.content.html_id}'),
                    document.getElementById('{self.buttons[tab].html_id}'))))""")

    async def _sync_visual_preference(self):
        if not self.closed and not self._starting():
            await asyncio.to_thread(self.services.sync_visual_preference, account_only=True)

    def _log_pixiv_open(self, *_):
        if not self.closed:
            self.services.shared_log.append(
                'ブラウザで Pixiv を開きました。PV拡張機能をお使いの場合、ページを開くと自動で Cookie が連携・更新されます。', level='info')

    def _cookie_banner_text(self):
        status = getattr(self.services, 'extension_bridge_status', 'disabled')
        if self._starting() and status == 'disabled':
            return '拡張機能の受信状態を確認中です。'
        return ('PV拡張機能をご利用中の場合、cookies.txtの手動DLは不要です。\n'
                + cookie_banner_second_line(status))

    def _build_cookie_banner(self):
        # Original gui.py cookie_banner: 青枠の情報帯。ヘッダーとタブバーの間。
        with ui.row().classes('pv-cookie-banner items-center no-wrap').props(
                'role=status data-testid=cookie-banner') as self.cookie_banner:
            ui.icon('info_outline').classes('pv-banner-icon').style('color:var(--pv-auth-blue)')
            with ui.column().classes('gap-0').style('flex:1 1 0;min-width:0'):
                ui.label('【Cookie未連携】').classes('pv-banner-title')
                self._cookie_help = ui.label(self._cookie_banner_text()).classes('pv-banner-body')
            link = ui.link('', 'https://www.pixiv.net/', new_tab=True).classes('pv-pill').props(
                'data-testid=cookie-banner-open aria-label=ブラウザでPixivを開く')
            with link:
                ui.icon('open_in_browser').style('font-size:18px')
                ui.label('Pixivを開く')
            link.props['rel'] = 'noopener noreferrer'
            close = ui.button(icon='close', color=None).classes('pv-hbtn pv-hit28').props(
                'flat round dense aria-label=閉じる data-testid=cookie-banner-close')
            close.on('click', self.close_cookie_banner, js_handler=dismiss_focus_js(self.cookie_banner))
        self.cookie_banner.set_visibility(False)

    def close_cookie_banner(self):
        self._banner_dismissed = True
        if self.cookie_banner is not None:
            self.cookie_banner.set_visibility(False)

    def _render_auth_status(self, status, notice=None):
        if self.closed or self.auth_label is None:
            return
        # A header event can retire stale rows before the next periodic tick.
        # Its draft-reader status is never authority for the bookmarked account.
        if self._startup_bookmarks_host is not None:
            self._refresh_startup_bookmarks()
        if self.active_tab == 'learning' and self.learning is not None:
            self.learning.discovery_auth_changed()
        profile = getattr(self.services, 'native_profile', None)
        present = getattr(profile, 'presented_auth_status', None)
        if present is not None:
            status = present(self.services, status)
        if getattr(self, '_presented_auth_status', None) == status and not notice:
            return
        self._presented_auth_status = status
        self.auth_label.set_text(status.text)
        # 色は CSS 変数（テーマ別。ライトでも 4.5:1 を保つ）から引く。
        tone = {AUTH_RED: 'red', AUTH_GREEN: 'green', AUTH_YELLOW: 'yellow',
                AUTH_BLUE: 'blue'}.get(status.color, 'primary')
        self.auth_label.props(f'data-tone={tone}')
        if not status.banner:
            self._banner_dismissed = False
        self.cookie_banner.set_visibility(status.banner and not self._banner_dismissed)
        if notice and (status.ok or status.level == 'restart'):
            with self.client:
                notify_action(notice, type='positive')

    async def _reconcile_shared_get_recovery(self, scope):
        if self.closed:
            return
        profile = getattr(self.services, 'native_profile', None)
        if profile is not None:
            await profile.reconcile_shared_get_recovery(scope)
        if self.request_status_view is not None and not self.closed:
            view = self.request_status_view
            await asyncio.to_thread(view.policy.confirm_gate_notices, recovered_shared_get=scope.gate)
            view.refresh()
        reconcile = getattr(self.gallery, 'reconcile_shared_get_recovery', None)
        if not self.closed and reconcile is not None:
            await reconcile()

    def _attach_auth_status(self):
        if self.get_recovery_view is not None:
            self.get_recovery_view.on_recovered = self._reconcile_shared_get_recovery
        profile = getattr(self.services, 'native_profile', None)
        if self.auth_label is None or profile is None:
            return
        holder = profile.auth_status
        self._auth_unsubscribe = holder.subscribe(self._render_auth_status)
        self._render_auth_status(holder.status)
        async def watch_auth():
            # Render already-observed readiness without waiting on the
            # credential check that can hold the same reconciliation lock.
            status = holder.status
            self._render_auth_status(status)
            if status.stop_reason != 'busy':
                return
            await profile.reconcile_busy_auth_status()
            self._render_auth_status(holder.status)

        self._auth_gate_timer = ui.timer(2, watch_auth)
        self._attach_followup(profile)
        # Once per process, only for a STOP-fenced profile; a no-op otherwise.
        if not self._starting() and not getattr(self.services, 'offline_profile_recovery', False):
            profile.start_startup_auth_check()

    def _attach_followup(self, profile):
        followup = getattr(profile, 'followup', None)
        if followup is None:
            return
        self._followup = followup
        self._followup_unsubscribe = followup.subscribe(self._on_followup)
        if followup.pending is not None:
            self._show_account_switch(followup.pending)

    def _on_followup(self, kind, payload):
        if self.closed:
            return
        with self.client:
            if kind == 'notice':
                notify_action(payload['text'], type=payload.get('type', 'info'))
            elif kind == 'account_switch':
                self._show_account_switch(self._followup.pending)
            elif kind == 'account_switch_closed':
                self._close_account_switch()

    def _show_account_switch(self, request):
        # Original gui.py confirm_dlg: the irreversible deletion needs an explicit yes.
        self._close_account_switch()
        if request is None:
            return
        with managed_dialog().props('persistent data-testid=account-switch-dialog') as dialog, dialog_card():
            title = ui.label('別アカウントのCookieを検出しました').classes('pv-dialog-title').props(
                'role=heading aria-level=2')
            dialog.props['aria-labelledby'] = title.html_id
            ui.label(
                f'現在保存されているフォロー中データ（お気に入り・ダウンロード状況などを含む）を'
                f'すべて削除し、アカウント（ID: {request.new_account}）の情報で再取得します。'
                'この操作は元に戻せません。よろしいですか？'
            ).classes('pv-subtitle')
            with dialog_actions():
                ui.button('キャンセル', on_click=self._followup.cancel_account_switch).props(
                    'flat no-caps autofocus data-testid=account-switch-cancel')
                ui.button('削除して再取得する', on_click=self._followup.confirm_account_switch).props(
                    'color=negative no-caps data-testid=account-switch-confirm')
        dialog.on('hide', dialog.delete)
        self.account_switch_dialog = dialog
        dialog.open()

    def _close_account_switch(self):
        dialog, self.account_switch_dialog = self.account_switch_dialog, None
        if dialog is not None and not dialog.is_deleted:
            if dialog.value:
                dialog.close()
            else:
                dialog.delete()

    def _preferences_available(self):
        return (getattr(self.services, 'preferences', None) is not None
                or (not self._starting() and getattr(self.services, 'native_profile', None) is not None
                    and (self._startup is None or self._settings_generation() is not None)))

    def _settings_generation(self):
        startup = getattr(self.services, 'media_startup', None)
        return startup.settings_generation(self.services) if startup is not None else None

    @staticmethod
    def _settings_startup_reason(startup, services):
        reason = startup.settings_block_reason(services)
        if reason in (None, 'verifying'):
            return '保存データを確認中です。確認が終わるまで設定は閲覧のみになります'
        message = {
            'generation_changed': '保存先の確認状態が変わりました。',
            'interrupted': '保存作品の確認が中断されました。',
            'timeout': '保存先の応答に時間がかかり、確認を完了できませんでした。',
            'permission': '保存先への読み取り権限を確認してください。',
            'priority_failed': '起動時の保存作品の確認に失敗しました。',
            'background_failed': '保存作品の残りの確認に失敗しました。',
            'publication_failed': '保存作品の確認結果を反映できませんでした。',
            'result_incomplete': '保存作品の確認結果が揃いませんでした。',
            'current_media_unknown': '現在の保存先のうごイラを確認できませんでした。',
        }[reason]
        return message + ' 設定は閲覧のみです。保存先の接続と状態を確認して再起動してください。'

    def _sync_startup_preferences(self):
        view = getattr(self, '_startup_preferences_view', None)
        if view is None or not view.opened:
            return
        generation = self._settings_generation()
        view.sync_startup_editing(
            generation, store=self.services.preferences,
            enabled_keys=self.services.preference_consumers() if generation is not None else (),
            reason=DemoShell._settings_startup_reason(self.services.media_startup, self.services))

    def _current_restore_guide(self):
        from ..lightweight_backup import restore_guide_sections
        return restore_guide_sections(self.services)

    def open_preferences(self, *, focus_key=None):
        if self.closed or not self._preferences_available():
            return
        if self._startup_preferences_view is not None and self._startup_preferences_view.opened:
            self._sync_startup_preferences()
            return
        if self._startup is not None and self._settings_generation() is None:
            from .preferences_view import PreferencesView

            if self._startup_preferences_view is None:
                snapshot_only = SimpleNamespace(snapshot=self.services.preferences.snapshot)
                self._startup_preferences_view = PreferencesView(
                    snapshot_only, readonly_reason=self._settings_startup_reason(self.services.media_startup, self.services),
                    backup_guide=self._current_restore_guide,
                    on_change=self.apply_preferences,
                    pixiv_actions_mode=getattr(self.services, 'pixiv_actions_mode', 'readonly'))
                self._startup_preferences_view.startup_permission = self._settings_generation
                self._startup_preferences_view.startup_options = self._settings_options
                with self.root:
                    self._settings_startup_timer = ui.timer(0.2, self._sync_startup_preferences)
            view = self._startup_preferences_view
            view.open(focus_key=focus_key)
            self._sync_startup_preferences()
            return
        self._ensure_settings_profile()
        if getattr(self.services, 'preferences', None) is None:
            if self.profile_view is not None:
                self.profile_view.open()
            return
        if self.preferences_view is None:
            from .preferences_view import PreferencesView
            self.preferences_view = PreferencesView(self.services.preferences,
                enabled_keys=self.services.preference_consumers(),
                on_change=self.apply_preferences,
                pixiv_actions_mode=getattr(self.services, 'pixiv_actions_mode', 'readonly'),
                **self._settings_options())
            if self._startup is not None:
                self.preferences_view.startup_permission = self._settings_generation
        self.preferences_view.open(focus_key=focus_key)

    def _ensure_settings_profile(self):
        profile = getattr(self.services, 'native_profile', None)
        if profile is not None and self.profile_view is None:
            self.profile_view = (profile.create_view(allow_auth=False)
                                 if getattr(self.services, 'offline_profile_recovery', False)
                                 else profile.create_view())
        return profile

    def _settings_options(self):
        from .following_sync_view import FollowingSyncView

        profile = self._ensure_settings_profile()
        if self.following_view is None:
            self.following_view = FollowingSyncView(self.services, allow_get=self._settings_actions_allowed)
        services = self.services
        exporting = services.legacy_metadata_export_available()
        backup_reason = ''
        try:
            backing_up = getattr(services, 'lightweight_backup_available', lambda: False)()
        except OSError:
            backing_up = False
            backup_reason = 'バックアップ元を確認できません。保存先の接続と読み取り権限を確認してください。'
        except (ValueError, RecursionError):
            backing_up = False
            backup_reason = 'バックアップ元の保存記録を読み取れません。設定と復元ガイドは利用できます。'
        return dict(
            novel_notice=getattr(services, 'novel_startup_notice', lambda: '')(),
            clear_cache=services.clear_shared_image_cache if services.shared_image_cache else None,
            desktop=services.desktop,
            pick_external_viewer=getattr(profile, 'pick_external_viewer', None),
            export_legacy=services.export_legacy_metadata if exporting else None,
            export_metadata=services.export_legacy_metadata_only if exporting else None,
            create_backup=services.create_lightweight_backup if backing_up else None,
                backup_guide=self._current_restore_guide,
            backup_unavailable_reason=backup_reason,
            pick_backup_folder=profile.pick_folder if profile is not None else None,
            extension_status=lambda: getattr(services, 'extension_bridge_status', 'disabled'),
            extension_snapshot=lambda: (services.extension_bridge.response_snapshot()
                                        if services.extension_bridge is not None else ({}, {})),
            native_profile=self.profile_view, following_sync=self.following_view,
            tagger=getattr(services, 'local_tagger', None),
            saved_tag_status=getattr(services, 'saved_tag_status', None),
            on_tagger_change=self._tagger_settings_changed,
            similarity_status=services.similarity_analysis_status if services.similarity_analysis_enabled else None,
            resume_similarity=services.rescan_similarity_analysis if services.similarity_analysis_enabled else None,
            visual_service=services if getattr(services, 'visual_preference_available', False) else None,
            build_automation=self._build_automation_settings,
            build_learning_reset=(self._build_learning_reset if
                getattr(services, 'discovery', None) is not None or
                getattr(services, 'learning', None) is not None else None))

    def _open_settings_view(self):
        pending = getattr(self, '_startup_preferences_view', None)
        return pending if pending is not None and pending.opened else self.preferences_view

    def _settings_actions_allowed(self):
        view = self._open_settings_view()
        return view is not None and view._can_edit()

    def refresh_open_settings(self, page):
        preferences = self._open_settings_view()
        profile = preferences.native_profile if preferences is not None else None
        if (preferences is None or not preferences.opened or preferences._finishing
                or profile is None):
            return False
        preference_draft = preferences.capture_draft()
        profile_draft = profile.capture_draft()
        dark = self.dark_mode.value
        self.close()
        page.clear()
        with page:
            build_demo_page(track_client=False)
            shell = self.client.pixivvault_shell
            if shell.dark_mode.value != dark:
                shell.toggle_theme()
            shell.open_preferences()
        view = shell._open_settings_view()
        if view is not None:
            view.restore_draft(preference_draft, profile_draft=profile_draft)
        return True

    def _build_learning_reset(self, is_open):
        from .learning_reset import LearningResetView

        learning = self._ensure_learning_view(mount=False)
        return LearningResetView(learning, learning.storage, is_open=is_open)

    def _build_automation_settings(self):
        self.automation.refresh_summary()
        for key, label in PROCESSES.items():
            with ui.row().classes('w-full items-center gap-1'):
                self.automation.preference_labels[key] = ui.label(self.automation.current[key].line(key))
                async def open_details(_, key=key):
                    await self._open_automation_from_settings(key)

                button = ui.button(f'{label}の詳細を開く…', color=None, on_click=open_details)
                button.classes('pv-btn-secondary pv-hit28').props(f'outline dense no-caps data-testid=preferences-automation-{key}')
                available = self._tab_available(key)
                button.set_enabled(available)
                if not available:
                    reason = ui.label('この起動では利用不可').classes('pv-field-hint').props(
                        f'data-testid=preferences-automation-{key}-unavailable')
                    button.props['aria-describedby'] = reason.html_id

    @property
    def scheduler_view(self):
        return self.automation.views.get('scheduler')

    @property
    def metadata_view(self):
        return self.automation.views.get('metadata')

    async def _open_automation_from_settings(self, key):
        view = self._open_settings_view()
        if view is None or not view._can_edit():
            return
        await view.finish_editing()
        if not view.opened:
            shell = self.client.pixivvault_shell
            if not shell.closed:
                shell.automation.open(key, from_settings=True)

    def _build_view_history(self):
        storage = getattr(self.services, 'discovery', None) or getattr(self.services, 'learning', None)
        if storage is None:
            return
        from .view_history_view import HeaderHistoryHost, ViewHistoryView
        self.view_history = ViewHistoryView(HeaderHistoryHost(self, storage), storage)
        self.view_history.on_count = self.set_view_history_count

    async def open_view_history(self):
        # 表示中のタブを保ったまま、共通ヘッダーの履歴を開く。
        if self.closed:
            return
        view = self.view_history
        if view is None or view.storage is None:
            notify_action('この起動設定では閲覧履歴の保存先が未接続のため利用できません。', type='warning')
            return
        await view.open()

    def set_view_history_count(self, count):
        if self.closed or self.view_history_button is None:
            return
        self.view_history_badge.set_text(str(count))
        self.view_history_badge.set_visibility(count > 0)
        self.view_history_tooltip.set_text(f'閲覧履歴 · {count}件')
        history = self.view_history.storage
        revision = getattr(history, 'view_history_revision', None)
        if revision != getattr(self, '_view_history_revision', None):
            self._view_history_revision = revision
            if self.library is not None:
                self.library.refresh_view_history()
            if self.bookmarks_host is not None:
                self.bookmarks_host.refresh_view_history()

    def sync_borrow(self):
        if self.closed or self.borrow_switch is None:return
        if getattr(self.services,'external_vault',None) is None:return
        gate=getattr(self.services,'premium_authorization',None)
        status=gate.status() if gate is not None else self.services.external_vault.status()
        verifying=bool(status.get('verifying') or getattr(self.borrow_dialog,'verification_requested',False))
        if self.borrow_switch.enabled == verifying:
            self.borrow_switch.set_enabled(not verifying)
        value = bool((status.get('enabled') or (status.get('pending') and not verifying)) if gate is not None else status.get('open'))
        if self.borrow_switch.value != value:
            self._syncing_borrow=True
            try:self.borrow_switch.set_value(value)
            finally:self._syncing_borrow=False
        if self.borrow_dialog is not None:
            self.borrow_dialog.sync_success_notice(status)
            if not verifying and status.get('error') == 'premium-recovery-failed':
                from ..premium_read import BORROW_STATE_ERROR
                self.borrow_dialog.notice.set_text(BORROW_STATE_ERROR)
        if self.personal_view is not None and self.personal_view.active:
            self.personal_view.availability(gate_status=status if gate is not None else None,
                                            update_notice=False)
        library = self.library
        if library is not None:
            library = getattr(library, 'views', {}).get('illustration', library)
            update = getattr(library, 'refresh_search_scope', None)
            if callable(update):
                update()
    def _borrow_switch_changed(self,event):
        # NiceGUI schedules async handlers after set_value has returned.
        if not self._syncing_borrow:
            return self.borrow_changed(event)

    async def borrow_changed(self,event):
        if self.closed:return
        vault=self.services.external_vault
        gate=getattr(self.services,'premium_authorization',None)
        if gate is not None:
            status=gate.status()
            if status.get('verifying'):
                if not event.value:await self.borrow_dialog.request_disable()
                self.sync_borrow()
                return
            if bool(event.value)==bool(status['enabled'] or status.get('pending')):return
            if event.value:
                self.sync_borrow()
                await self.borrow_dialog.request_enable()
            else:
                if status.get('pending'):
                    self.borrow_dialog.cancel_password_prompt()
                await self.borrow_dialog.request_disable()
            self.sync_borrow();return
        if bool(event.value)==bool(vault.status().get('open')):return
        if event.value:
            # ON always goes through the password/setup flow. No credentials
            # are copied into the browser and the switch itself sends no HTTP.
            with self.root: notify_action('\u501f\u7528\u30d7\u30ec\u30df\u30a2\u30e0\u306e\u8a8d\u8a3c\u3092\u5229\u7528\u3067\u304d\u307e\u305b\u3093\u3002',type='warning', important=True)
        else:
            import asyncio
            try:await asyncio.to_thread(vault.lock_explicitly)
            except Exception:notify_action('次回も OFF にする設定を保存できませんでした。',type='warning', important=True)
        self.sync_borrow()
    def open_premium_search(self,word):
        self.show('personal')
        if self.personal_view is not None and word.strip():
            self.personal_view.open_with_tag(word.strip())
    def apply_preferences(self,snapshot=None):
        self.services.apply_preferences(snapshot)
        from .pixiv_action_buttons import refresh_client_pixiv_actions
        refresh_client_pixiv_actions(self.services)
        if self.learning is not None:
            self.learning.refresh_prefetch()
            self.learning.watch_local_seeds()
            self.learning._update_buttons()
        refresh = getattr(self.job_views.get('download'), 'refresh_bookmark_layout', None)
        if callable(refresh):refresh()

    def _tagger_settings_changed(self):
        if self.learning is not None:
            self.learning.refresh_tagger_order()
        for view in (self.gallery, self.personal_view):
            changed=getattr(view, 'local_tags_changed', None)
            if callable(changed):changed()

    def _reflect_uid_once(self, dialog) -> None:
        # プロセス起動時に1回だけ（シェルは画面を開くたびに作られる）。
        if getattr(self.services, 'uid_file_reflected', False):
            return
        self.services.uid_file_reflected = True
        dialog.reflect_uid_file_at_startup()

    def _tab_available(self, tab: str) -> bool:
        if self._starting() and tab not in ('download', 'bookmarks'):
            return False
        services = self.services
        profile = getattr(services, 'profile_root', None) is not None
        return (tab in AVAILABLE_TABS and
                (tab != 'history' or getattr(services, 'save_exports', None) is not None
                 or getattr(services, 'managed_backup_history_available', False)
                 or getattr(services, 'legacy_backup_history_available', False)) and
                (tab != 'bookmarks' or services.managed_downloads is not None
                 or (services.novel_jobs is None and services.ugoira is None)) and
                (tab != 'metadata' or services.managed_downloads is not None) and
                (tab != 'dedup' or profile or services.duplicate_inspection is not None) and
                (tab != 'recommend' or services.recommendations is not None) and
                (tab != 'personal' or profile or getattr(services, 'external_vault', None) is not None))

    def _update_tabs(self) -> None:
        self.nav_current.set_text(dict(NAVIGATION).get(self.active_tab, "直近のバックアップ"))
        for key, button in self.buttons.items():
            if key == self.active_tab:
                button.classes(add="pv-tab-active")
                button.props["aria-current"] = "page"
            else:
                button.classes(remove="pv-tab-active")
                button.props.pop("aria-current", None)

    def _legacy_failed_refreshed(self, legacy):
        if self.closed or legacy is not self.failed_records:
            return
        legacy.root.set_visibility(self.active_tab == 'failed')
        managed = self.job_views.get('failed')
        if managed is not None:
            managed.refresh()

    def _startup_bookmark_token(self):
        # Only accept the exact published token and its currently verified
        # live-reader scope. A prior-owner marker alone cannot authorize rows.
        services = self.services
        token = services.bookmark_snapshot_token()
        if token is None:
            return None
        publication = getattr(services, '_bookmark_refresh_publication', None)
        if publication is not None and publication[2] is token:
            scope = publication[1]
        elif getattr(services, '_bookmark_restored_token', None) is token:
            scope = getattr(services, '_bookmark_restored_scope', None)
        else:
            return None
        if type(scope) is not AccountScope:
            return None
        try:
            scope.verify_current(services)
        except AccountMismatch:
            return None
        return token

    def _refresh_startup_bookmarks(self):
        view = self._startup_bookmarks_host
        if self.closed or self.services.closing or view is None:
            return
        token = self._startup_bookmark_token()
        if token is not self._startup_bookmarks_version:
            if token is None:
                from ..bookmark_state import BookmarkState

                view.state.close()
                view.state = BookmarkState()
            else:
                view.state.adopt_cache(self.services.bookmark_remote_snapshot(),
                                       self.services.bookmark_local_snapshot(),
                                       self.services.bookmark_cache_fetched_at)
            self._startup_bookmarks_version = token
            self._startup_bookmarks_partial = token is not None and bool(
                getattr(self.services, 'bookmark_snapshot_is_partial', False))
            view.refresh()
        if view.state.has_remote_cache and self._startup_bookmarks_partial:
            message = '保存作品を確認中です。保存済みの表示分のみです。全件の更新は確認完了後に行えます。'
        elif view.state.has_remote_cache:
            message = '保存作品を確認中です。保存済みの一覧だけ表示しています。'
        elif self._startup.failed:
            message = '保存作品を確認できませんでした。ブックマーク一覧の読み込みを保留しています。'
        else:
            message = '保存作品を確認中です。ブックマーク一覧を読み込む準備をしています。'
        view.persistence_status.set_text(message)

    async def _watch_startup_bookmarks(self):
        self._refresh_startup_bookmarks()
        view = self._startup_bookmarks_host
        if (self.closed or self.services.closing or view is None or not view.state.active
                or not self._starting() or self._startup.failed or view.state.has_remote_cache):
            return
        reader = getattr(self.services, 'live_client', None)
        identity = observed_account(reader)
        if not identity:
            return
        epoch = getattr(reader, '_auth_epoch', 0)
        scope = self._startup_bookmark_restore_scope
        if scope is not None and scope[0] is reader and scope[1:] == (identity, epoch):
            return
        self._startup_bookmark_restore_scope = (reader, identity, epoch)
        # A normal identity check, if required, belongs to its existing owner.
        # This can only rehydrate the local cache for an already verified reader.
        try:
            await self.services.restore_bookmark_cache(verified_only=True)
        except RuntimeError:
            # A switch or shutdown can supersede the local read.
            pass
        if view is self._startup_bookmarks_host:
            self._refresh_startup_bookmarks()

    def _persist_startup_displayed_bookmarks(self, work_ids):
        # The visible page may retain metadata, not open images or send requests.
        # Never persist an old view after ownership/epoch was superseded.
        token = self._startup_bookmarks_version
        if (self.closed or self.services.closing or self._startup_bookmarks_partial
                or token is None or token is not self._startup_bookmark_token()):
            return
        save_rows = getattr(self.services, 'persist_displayed_bookmark_rows', None)
        if save_rows is not None:
            save_rows(token, work_ids)

    def _ensure_startup_bookmarks(self):
        if self._startup_bookmarks_host is None:
            from ..bookmark_state import BookmarkState
            from .bookmark_view import BookmarkView

            # Existing bookmark surface, but no image, open, refresh, author,
            # download, or other callbacks that could do native work.
            view = BookmarkView(BookmarkState(), standalone=True, can_open=lambda _: False)
            if hasattr(view, 'partial_snapshot'):
                view.partial_snapshot = lambda: self._startup_bookmarks_partial
                view.on_displayed_rows = self._persist_startup_displayed_bookmarks
            with self.content:
                view.apply_card_size(self.card_size)
                view.render()
                view.retry.disable()
                self._startup_bookmarks_timer = ui.timer(1.0, self._watch_startup_bookmarks)
            self._startup_bookmarks_host = view
        self._refresh_startup_bookmarks()

    def _close_startup_bookmarks(self):
        if self._startup_bookmarks_timer is not None:
            self._startup_bookmarks_timer.cancel()
            self._startup_bookmarks_timer = None
        if self._startup_bookmarks_host is not None:
            self._startup_bookmarks_host.close()
            self._startup_bookmarks_host.root.delete()
            self._startup_bookmarks_host = None
        self._startup_bookmarks_version = None
        self._startup_bookmarks_partial = False
        self._startup_bookmark_restore_scope = None

    def _ensure_bookmarks_host(self):
        if self.bookmarks_host is None:
            from .library_view import LibraryView
            with self.content:
                self.bookmarks_host = LibraryView(
                    self.services, card_size=self.card_size, on_size_change=self.change_card_size,
                    navigation_view='bookmarks', opening_bookmarks=True)

    def _show_startup_tab(self, tab):
        self._startup_navigation = True
        try:
            self.show(tab)
        finally:
            self._startup_navigation = False

    def show(self, tab: str) -> None:
        if self.closed or not self._tab_available(tab):
            return
        if tab == self.active_tab:
            if tab == 'learning' and self.learning is not None and not self._startup_navigation:
                self.learning.request_discovery_on_open()
            return
        if tab in PROCESSES:
            self.automation.open(tab)
            return
        if not self._startup_navigation:
            note = getattr(self.services, 'note_foreground_ui_activity', None)
            if callable(note):
                note(1.2)
        previous = self.active_tab
        if self.view_history is not None:
            self.view_history.forget_resume()
            self.view_history.viewer.close_viewer(restore_focus=False)  # 履歴から開いた作品は別タブへ持ち越さない
        if previous == 'ranking':
            self.gallery.set_viewer_active(False)
        if previous == 'library' and self.library is not None:
            self.library.set_active(False)
        if previous == 'bookmarks':
            if self.bookmarks_host is not None:
                self.bookmarks_host.set_active(False)
            if self._startup_bookmarks_host is not None:
                self._startup_bookmarks_host.set_active(False)
        if previous == 'failed' and self.failed_records is not None:
            self.failed_records.set_active(False)
        if previous in self.job_views:
            self.job_views[previous].set_active(False)
        if tab == 'history' and self.backup_view is None:
            from .viewer_backup_view import ViewerBackupView
            with self.content:
                self.backup_view=ViewerBackupView(self.services,card_size=self.card_size,on_size_change=self.change_card_size,
                                                  on_open_preferences=self.open_preferences)
        if tab == "learning":
            self._ensure_learning_view()
        created_library_active = False
        if tab == "library" and self.library is None:
            from .library_view import LibraryView
            with self.content:
                if len(self.saved_media_kinds) > 1:
                    from .media_views import MediaLibraryView
                    self.library = MediaLibraryView(self.services, card_size=self.card_size,
                                                   on_size_change=self.change_card_size,on_premium_search=self.open_premium_search, navigation_view="downloaded",
                                                   on_open_preferences=self.open_preferences, active=True)
                    created_library_active = True
                elif 'ugoira' in self.saved_media_kinds:
                    from .ugoira_view import UgoiraLibraryView
                    self.library = UgoiraLibraryView(self.services)
                elif 'novel' in self.saved_media_kinds:
                    from .novel_save_view import NovelLibraryView
                    self.library = NovelLibraryView(self.services)
                else:
                    self.library = LibraryView(self.services, card_size=self.card_size,
                                           on_size_change=self.change_card_size,on_premium_search=self.open_premium_search, navigation_view="downloaded",
                                           on_open_preferences=self.open_preferences)
        if tab == 'bookmarks':
            if self._starting():
                self._ensure_startup_bookmarks()
            else:
                self._close_startup_bookmarks()
                self._ensure_bookmarks_host()
        if tab == 'recommend' and self.recommend_view is None:
            from .recommend_view import RecommendView
            with self.content:
                self.recommend_view = RecommendView(self.services, card_size=self.card_size, on_size_change=self.change_card_size, on_open=self.open_recommended,
                    on_navigate_to_learning=lambda: self.show('learning'),
                    on_search_tag=self.open_premium_search,
                    on_enqueue=self.services.save_explicit_work if self.services.managed_downloads else None,
                    on_queue=getattr(self.services, 'queue_explicit_work', None)
                    if self.services.managed_downloads else None)
        if tab == 'personal' and self.personal_view is None:
            from .personal_ranking_view import PersonalRankingView
            with self.content:
                self.personal_view = PersonalRankingView(self.services, card_size=self.card_size,
                                                        on_size_change=self.change_card_size, initially_active=True)
        elif self.personal_view is not None:
            self.personal_view.root.set_visibility(tab == 'personal')
            self.personal_view.set_active(tab == 'personal')
        if tab == 'dedup' and self.duplicate_view is None:
            from .duplicate_view import DuplicateView
            with self.content:
                self.duplicate_view = DuplicateView(self.services.duplicate_inspection,
                    event_services=self.services,
                    open_trash=(getattr(self.services,'open_duplicate_quarantine',None)
                        if getattr(self.services,'desktop',None) is not None else None))
        if tab == "failed" and self.failed_records is None and self.services.failed_records_available:
            from .failed_records_view import FailedRecordsView
            with self.content:
                self.failed_records = FailedRecordsView(self.services, on_refreshed=self._legacy_failed_refreshed)
        show_failures = tab == "failed" and (
            self.services.jobs is not None or
            (self.failed_records is None and getattr(self.services, 'profile_root', None) is not None))
        if (tab in {"download", "queue"} or show_failures) and tab not in self.job_views:
            from .job_views import DownloadView, QueueView
            has_settings = (getattr(self.services, "preferences", None) is not None
                            or getattr(self.services, "native_profile", None) is not None)
            open_settings = self.open_preferences if has_settings else None
            with self.content:
                if tab == "download" and self.services.managed_downloads is not None:
                    # 元の統合ダウンロード画面。作品単位の確認・小説・うごイラは「詳細」の中の従来画面に残す。
                    from .unified_download_view import UnifiedDownloadView
                    if self.multiple_media:
                        from .media_views import MediaDownloadView
                        legacy = lambda: MediaDownloadView(
                            self.services, navigate=self.show, on_open_preferences=open_settings)
                    else:
                        legacy = None
                    self.job_views[tab] = UnifiedDownloadView(self.services, navigate=self.show,
                                                              legacy_factory=legacy,
                                                              on_open_preferences=open_settings)
                elif tab == "download" and self.multiple_media:
                    from .media_views import MediaDownloadView
                    self.job_views[tab] = MediaDownloadView(
                        self.services, navigate=self.show, on_open_preferences=open_settings)
                elif tab == "download" and self.services.ugoira is not None:
                    from .ugoira_view import UgoiraDownloadView
                    self.job_views[tab] = UgoiraDownloadView(self.services, navigate=self.show)
                elif tab == "download" and self.services.novel_jobs is not None:
                    from .novel_save_view import NovelDownloadView
                    self.job_views[tab] = NovelDownloadView(self.services, navigate=self.show)
                elif tab == "download":
                    self.job_views[tab] = DownloadView(self.services, on_open_preferences=open_settings)
                else:
                    alongside_legacy = tab == "failed" and self.failed_records is not None
                    self.job_views[tab] = QueueView(
                        self.services, failed_only=tab == "failed", alongside_legacy=alongside_legacy,
                        on_failed_count=self.failed_records.set_managed_failure_count if alongside_legacy else None,
                    )
        if self.backup_view is not None:
            self.backup_view.root.set_visibility(tab=='history')
            self.backup_view.set_active(tab=='history')
        self.active_tab = tab
        self.gallery.root.set_visibility(tab == "ranking")
        if tab == "ranking":
            self.gallery.set_viewer_active(True)
        if self.library is not None:
            self.library.root.set_visibility(tab == "library")
            if tab == "library" and not created_library_active:
                self.library.set_active(True)
        if self._startup_bookmarks_host is not None:
            view = self._startup_bookmarks_host
            if tab == 'bookmarks':
                self._refresh_startup_bookmarks()
                view.set_active(True)
            view.root.set_visibility(tab == 'bookmarks')
        if self.bookmarks_host is not None:
            self.bookmarks_host.root.set_visibility(tab == "bookmarks")
            if tab == "bookmarks":
                self.bookmarks_host.set_active(True)
        if self.learning is not None:
            self.learning.root.set_visibility(tab == "learning")
            self.learning.set_active(tab == "learning", discovery_requested=not self._startup_navigation)
        if self.failed_records is not None:
            legacy = self.failed_records
            self.failed_records.root.set_visibility(tab == "failed")
            if tab == "failed":
                self.failed_records.set_active(True)
        if self.duplicate_view is not None:
            self.duplicate_view.root.set_visibility(tab == 'dedup')
            self.duplicate_view.set_active(tab == 'dedup')
        if self.recommend_view is not None:
            self.recommend_view.root.set_visibility(tab == 'recommend')
            self.recommend_view.set_active(tab == 'recommend')
        for key, view in self.job_views.items():
            view.root.set_visibility(tab == key)
            if tab == key:
                view.set_active(True)
        self._update_tabs()
        if tab == "ranking" and self.client.has_socket_connection:
            self.client.run_javascript(f"""requestAnimationFrame(() => {{
                const node = document.getElementById('{self.buttons[tab].html_id}');
                if (!matchMedia('(max-width:640px)').matches && node?.isConnected && node.getAttribute('aria-current') === 'page' &&
                    node.getClientRects().length)
                    node.focus({{preventScroll:true}});
            }})""")

    def open_recommended(self, work_id):
        self.show('library')
        if self.library is None or not self.library.open_saved_work(work_id):
            notify_action('この作品の保存画像はありません。元のおすすめを再取得したとは扱いません。', type='warning')

    def toggle_theme(self) -> None:
        if self.closed:
            return
        self.dark_mode.toggle()
        dark = self.dark_mode.value
        label = 'ライトモードへ切り替え' if dark else 'ダークモードへ切り替え'
        self.theme_button.icon = 'light_mode' if dark else 'dark_mode'
        self.theme_button.props(f'aria-label={label}')
        self.theme_tooltip.set_text(label)

    def _ensure_learning_view(self, *, mount=True):
        if self.learning is None:
            from .learning_view import LearningView
            from .deferred_slot import DeferredSlot

            with self.content, DeferredSlot() as self._learning_slot:
                self.learning = LearningView(self.services, on_open_preferences=self.open_preferences,
                                             on_history_count=self.set_view_history_count)
        if mount:
            self._learning_slot.mount()
        return self.learning

    def change_card_size(self, size: str) -> None:
        if size not in MAX_COLUMNS:
            raise ValueError("invalid card size")
        if self.closed:
            return
        store = getattr(self.services, "preferences", None)
        if store is not None:
            try:
                current = store.snapshot()
                if current.values["grid_card_size_mode"] != size:
                    store.update({"grid_card_size_mode": size}, expected_revision=current.revision)
            except Exception:
                notify_action("カードサイズを保存できません。再度お試しください。", type="warning", important=True)
                return
        self.card_size = size
        if self.backup_view is not None:self.backup_view.apply_card_size(size)
        self.gallery.apply_card_size(size)
        if self.library is not None:
            self.library.apply_card_size(size)
        if self.bookmarks_host is not None:
            self.bookmarks_host.apply_card_size(size)
        if self.recommend_view is not None:
            self.recommend_view.apply_card_size(size)
        if getattr(self, 'personal_view', None) is not None:
            self.personal_view.apply_card_size(size)

    def _notify_ugoira_fallback(self):
        owner = getattr(self.services, 'ugoira', None)
        if self.closed or owner is None:
            return
        for job in owner.jobs.snapshot():
            key = (job.job_id, job.attempt)
            if job.state not in ('done', 'stopped', 'error') or key in self._ugoira_notified:
                continue
            self._ugoira_notified.add(key)
            message = owner.fallback_message(job)
            if message:
                with self.client:
                    notify_action(message, type='warning')

    def close(self) -> None:
        if self._auth_unsubscribe is not None:
            self._auth_unsubscribe()
            self._auth_unsubscribe = None
        if self._followup_unsubscribe is not None:
            self._followup_unsubscribe()
            self._followup_unsubscribe = None
        if self.closed:
            return
        self.closed = True
        if getattr(self, '_settings_startup_timer', None) is not None:
            self._settings_startup_timer.cancel()
        if getattr(self, '_auth_gate_timer', None) is not None:
            self._auth_gate_timer.cancel()
        if self._visual_timer is not None:
            self._visual_timer.cancel()
        if self._borrow_timer is not None:self._borrow_timer.deactivate()
        if self._ugoira_timer is not None:self._ugoira_timer.deactivate()
        if self.borrow_dialog is not None:self.borrow_dialog.close()
        self.saved_folder_button.close()
        if self.get_recovery_view is not None:self.get_recovery_view.close()
        if self.request_status_view is not None:self.request_status_view.close()
        self.gallery.close()
        if self.view_history is not None:self.view_history.close()
        if self.backup_view is not None:self.backup_view.close()
        if self.library is not None:
            self.library.close()
        if self.bookmarks_host is not None:
            self.bookmarks_host.close()
        self._close_startup_bookmarks()
        if self.learning is not None:
            self.learning.close()
        if self.failed_records is not None:
            self.failed_records.close()
        self.automation.close()
        if self.duplicate_view is not None:
            self.duplicate_view.close()
        if self.recommend_view is not None:
            self.recommend_view.close()
        for view in (self.personal_view, self.preferences_view, self._startup_preferences_view,
                     self.profile_view, self.following_view):
            if view is not None:
                view.close()
        for view in self.job_views.values():
            view.close()
        # A native client can outlive this shell. Retire its actions hub and
        # remove only callbacks for views that this shell has just closed.
        if self._view_delete_handlers is not None:
            from .pixiv_action_buttons import close_client_pixiv_actions

            close_client_pixiv_actions(self.services, self.client)
            handlers = self.client.delete_handlers
            handlers[:] = [handler for handler in handlers if handler not in self._view_delete_handlers]
            self._view_delete_handlers.clear()
            self.client.pixivvault_view_delete_handlers = None
        # サービスはアプリが所有する。画面が閉じても共有キャッシュを終了しない。


def build_demo_page(*, track_client=True) -> None:
    ui.context.client.pixivvault_shell = DemoShell(get_services(app), track_client=track_client)
