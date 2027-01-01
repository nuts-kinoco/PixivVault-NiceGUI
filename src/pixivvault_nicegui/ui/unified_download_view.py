"""「ダウンロード」タブ: 元の統合ダウンロード画面（Flet 版 unified_download_tab.py）の復元。

構成: 見出し＋補助文 / 一覧（モード切替・絞り込み・道具行・作者表・50 人ページ送り）/
開閉式の右パネル（この回の対象・☆の自動監視・実行行）/ 下の進捗帯。
実行は `services.start_batch_run`（BatchRunEngine）へ渡す。一時停止・停止・再開もエンジンへ。
判断は `unified_download_state` の純関数に任せ、この画面は描くだけにする。

移植版独自の機能（作品単位の確認、IDから作品を確認、作者個別設定、未フォロー作者を確認、
ブックマークの選択など）は、これまでの `ManagedDownloadView`（または複数媒体のときは
`MediaDownloadView`）をそのまま「作品単位で選ぶ（詳細）」ダイアログの中に残した。
画面を開いただけでは通信しない（作者表はフォロー台帳のローカル読みだけ）。
"""
from __future__ import annotations

import asyncio
from html import escape
import queue
import re
import time
from datetime import datetime

from nicegui import ui

from .view_lifetime import register_view_cleanup
from ..account_scope import AccountMismatch, AccountScope, observed_account
from ..following_sync import subscribe_owner_on_loop
from .. import unified_download_state as U
from .management_dialog import bind_menu_open_focus, focus_after_dialog, managed_dialog
from .action_controls import danger_button, dialog_actions, dialog_card, secondary_button
from ..download_estimate import EstimateSelection
from .download_estimate import DownloadEstimatePanel

PAGE_SIZE = 50
BODY_MIN_H = 240            # 元 BODY_MIN_H: 左右カラムがこれを下回ったら詳細を自動で閉じる
SUMMARY_BAND_H = 56         # 140 - 84
BAND_CLOSED_H, BAND_OPEN_H = 68, 124
LEFT_W, RIGHT_W = 776, 460
TYPE_CYCLE = ("illust", "novel", "both")
TYPE_LABELS = {"illust": "イラスト・漫画", "novel": "小説", "both": "両方"}
TYPE_TOOLTIPS = {"illust": "イラスト・漫画のみ", "novel": "小説のみ", "both": "イラスト・漫画+小説（両方）"}
TYPE_ICONS = {"illust": "image", "novel": "article", "both": "library_books"}
NEED_TARGET = "左の一覧で作者を選ぶと押せます"
_AUTHOR_ID = re.compile(r"[1-9][0-9]{0,19}\Z")

CSS = """
.pv-ud { width:100%; min-width:0; flex:1 1 0; min-height:0; display:flex; flex-direction:column; gap:2px; box-sizing:border-box; padding:0; overflow:auto; }
.pv-ud * { box-sizing:border-box; }
.pv-ud-header { width:100%; flex:0 0 auto; min-height:34px; padding:0 4px; display:flex; flex-direction:row; align-items:center; justify-content:space-between; gap:6px 12px; flex-wrap:nowrap; }
.pv-ud-header-left { display:flex; flex-direction:row; align-items:center; gap:10px; flex:0 1 auto; min-width:0; flex-wrap:wrap; }
.pv-ud-header-right { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
.pv-ud-header-right .pv-ud-tbtn { padding-inline:6px; min-width:32px; justify-content:center; }
.pv-ud-panel-toggle { display:inline-flex; align-items:center; gap:4px; height:32px; padding:0 10px; border:1px solid var(--pv-primary); border-radius:8px; background:var(--pv-surface); color:var(--pv-primary); font:inherit; font-size:13px; white-space:nowrap; cursor:pointer; }
.pv-ud-panel-toggle[aria-expanded=true] { background:var(--pv-accent-tint); }
.pv-ud-panel-toggle .q-icon { font-size:18px; }
.pv-ud-title { font-size:19px; color:var(--pv-text); line-height:27px; white-space:nowrap; }
.pv-ud-sub { font-size:11px; color:var(--pv-muted); }
.pv-ud-body { flex:1 1 0; min-height:288px; display:flex; flex-direction:row; gap:10px; width:100%; }
.pv-ud-left { flex:1 1 776px; min-width:0; min-height:0; display:flex; flex-direction:column; gap:2px; padding:2px 6px; background:var(--pv-surface); border:1px solid var(--pv-border); border-radius:12px; }
.pv-ud-right { flex:0 1 460px; min-width:0; min-height:0; display:flex; flex-direction:column; gap:6px; overflow-y:auto; }
.pv-ud-right > .pv-ud-card { flex:0 0 auto; padding:8px 12px; gap:4px; }
.pv-ud-right > .pv-ud-target-card { flex:1 0 98px; }
.pv-ud-pane { flex:1 1 0; min-height:0; display:flex; flex-direction:column; gap:2px; }
.pv-ud-moderow { display:flex; flex-direction:row; gap:4px; flex:0 0 34px; height:34px; }
.pv-ud-header .pv-ud-moderow { flex:0 0 auto; height:34px; display:grid; grid-template-columns:1fr 1fr; gap:4px; }
.pv-ud-mode { flex:1 1 0; height:34px; border:0; border-radius:8px; background:var(--pv-raised); color:var(--pv-text); font:inherit; font-size:14px; font-weight:500; cursor:pointer; }
.pv-ud-header .pv-ud-mode { flex:none; padding:0 14px; white-space:nowrap; height:34px; }
.pv-ud-mode[data-selected=true] { background:#0096FA; color:#0b0b10; }
.pv-ud-mode[disabled] { cursor:default; }
.pv-ud-searchrow { display:flex; align-items:center; gap:2px 8px; flex:0 0 auto; flex-wrap:wrap; }
.pv-ud-search { width:300px; max-width:100%; flex:0 1 300px; min-width:0; }
.pv-ud-search :is(.q-field__control, .q-field__marginal) { height:34px; min-height:34px; }
.pv-ud-search .q-field__control { background:var(--pv-surface); }
.pv-ud-search .q-field__native, .pv-ud-search .q-field__label { font-size:16px; }
.pv-ud-search.q-field--dense.q-field--labeled .q-field__native { line-height:17px; padding-block:16px 1px; }
.pv-ud-search.q-field--float .q-field__label { top:7px; min-height:18px; line-height:18px; }
.pv-ud-search .q-field__focusable-action { min-inline-size:28px; min-block-size:28px; }
.pv-ud-searchrow .pv-ud-note { margin-left:auto; }
@media (max-width:960px) {
  .pv-ud-header { flex-wrap:wrap; }
  .pv-ud-header-left { flex:1 1 100%; }
  .pv-ud-header .pv-ud-moderow { flex:1 1 auto; }
}
.pv-ud-idrow { display:flex; flex-direction:row; align-items:center; gap:8px; padding:8px; border-radius:8px; background:rgba(0,150,250,.10); flex:0 0 auto; }
.pv-ud-idrow span { font-size:12px; color:var(--pv-text); flex:1 1 auto; }
.pv-ud-tools { display:flex; align-items:center; gap:4px; flex:1 1 100%; flex-wrap:wrap; min-height:32px; }
.pv-ud .pv-ud-tools .pv-ud-tbtn { padding-inline:8px; }
@media (max-width:720px) {
  .pv-ud .pv-ud-header { gap:3px 8px; }
  .pv-ud-header-left { flex:1 1 auto; }
  .pv-ud-header .pv-ud-moderow { flex:0 0 auto; }
  .pv-ud-header .pv-ud-mode { padding-inline:8px; }
  .pv-ud-header-right { margin-left:auto; }
  .pv-ud .pv-ud-searchrow .pv-ud-tools { flex:1 1 100%; }
  .pv-ud-right > .pv-ud-target-card { flex:0 0 auto; }
}
@media (min-width:1024px) {
  .pv-ud[data-panel=false] .pv-ud-search { flex:1 1 224px; max-width:360px; }
  .pv-ud[data-panel=false] .pv-ud-tools { flex:1 1 auto; }
}
@media (min-width:1024px) and (max-width:1151px) {
  .pv-ud[data-panel=false] .pv-ud-tools .pv-ud-tbtn { gap:4px; padding-inline:4px; }
  .pv-ud[data-panel=false] .pv-ud-tools .pv-ud-sortbtn { padding-inline:4px; }
}
@media (min-width:721px) and (max-width:1023px) {
  .pv-ud[data-panel=true] .pv-ud-body { flex-direction:column; flex:0 0 auto; }
  .pv-ud[data-panel=true] :is(.pv-ud-left,.pv-ud-right) { flex:0 0 360px; }
}
.pv-ud-tbtn { display:inline-flex; align-items:center; gap:8px; height:32px; padding:0 14px; border:0; border-radius:16px; background:transparent; color:var(--pv-primary); font:inherit; font-size:14px; cursor:pointer; white-space:nowrap; }
.pv-ud-tbtn .q-icon { font-size:18px; color:var(--pv-muted); }
.pv-ud-tbtn[data-on=true] .q-icon { color:var(--pv-download-accent-text); }
.pv-ud-tbtn:disabled { opacity:.45; cursor:default; }
.pv-ud-div { width:1px; height:20px; background:var(--pv-border); }
.pv-ud-grow { flex:1 1 auto; }
.pv-ud-sortbtn { display:inline-flex; align-items:center; gap:2px; border:0; background:transparent; color:var(--pv-text); font:inherit; font-size:12px; cursor:pointer; padding:0 8px; height:28px; }
.pv-ud-sortbtn .q-icon { font-size:16px; color:var(--pv-muted); }
.pv-ud-ibtn { flex:0 0 28px; width:28px; min-width:28px; height:28px; min-height:28px; padding:0; border:0; border-radius:14px; background:transparent; color:var(--pv-muted); display:inline-flex; align-items:center; justify-content:center; cursor:pointer; }
.pv-ud-ibtn .q-icon { font-size:14px; }
.pv-ud-ibtn[data-on=true] { color:var(--pv-download-accent-text); }
.pv-ud-ibtn:disabled { opacity:.4; cursor:default; }
.pv-ud-note { display:flex; flex-direction:row; align-items:center; gap:2px; flex:0 0 auto; font-size:11px; line-height:17px; color:var(--pv-muted); min-height:17px; }
.pv-ud-table { flex:1 1 0; min-height:0; display:flex; flex-direction:column; gap:0; }
.pv-ud-thead { display:flex; flex-direction:row; align-items:center; gap:8px; padding:4px 8px; border-bottom:1px solid var(--pv-border); flex:0 0 auto; font-size:11px; color:var(--pv-muted); }
.pv-ud-thead .pv-ud-star { height:16px; }
.pv-ud-list { flex:1 1 0; min-height:0; overflow-y:auto; display:flex; flex-direction:column; gap:4px; }
.pv-ud-row { display:flex; flex-direction:row; align-items:center; gap:8px; height:34px; flex:0 0 34px; padding:0 8px; border-bottom:1px solid var(--pv-border); cursor:pointer; }
.pv-ud-list .pv-ud-row.pv-focus-ring:focus-visible { outline:var(--pv-focus-ring-outline); outline-offset:-2px; box-shadow:none; }
.pv-ud-check { position:relative; flex:0 0 16px; width:16px; height:16px; border-radius:4px; background:var(--pv-raised); border:1px solid var(--pv-muted); display:flex; align-items:center; justify-content:center; color:#0b0b10; }
.pv-ud-check .q-icon { font-size:12px; }
.pv-ud-check[data-state=all], .pv-ud-check[data-state=partial], .pv-ud-row[data-picked=true] .pv-ud-check { background:#0096FA; border-color:#0096FA; }
.pv-ud-star { position:relative; flex:0 0 22px; width:22px; height:22px; display:flex; align-items:center; justify-content:center; color:var(--pv-muted); cursor:pointer; }
.pv-ud-star .q-icon { font-size:15px; }
.pv-ud-star[data-on=true] { color:var(--pv-download-accent-text); }
.pv-ud-c-name { flex:1 1 210px; min-width:0; font-size:13px; color:var(--pv-text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pv-ud-running .pv-ud-row[data-picked=false] .pv-ud-c-name { color:var(--pv-muted); }
.pv-ud-c-id { flex:0 0 96px; width:96px; font-size:11.5px; font-family:Consolas, monospace; color:var(--pv-muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pv-ud-c-count { flex:0 0 86px; width:86px; text-align:right; font-size:11.5px; font-family:Consolas, monospace; color:var(--pv-muted); }
.pv-ud-c-last { flex:0 1 132px; min-width:84px; text-align:right; font-size:11.5px; font-family:Consolas, monospace; color:var(--pv-muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pv-ud-thead .pv-ud-c-name, .pv-ud-thead .pv-ud-c-id, .pv-ud-thead .pv-ud-c-count, .pv-ud-thead .pv-ud-c-last { font-family:inherit; font-size:11px; color:var(--pv-muted); }
.pv-ud-empty { padding:8px 12px; font-size:11.5px; color:var(--pv-muted); }
.pv-ud-bm { flex:1 1 0; min-height:0; overflow-y:auto; display:flex; flex-direction:column; gap:10px; }
.pv-ud-bm p { margin:0; font-size:11px; color:var(--pv-muted); }
.pv-ud-card { flex:1 1 0; min-height:0; display:flex; flex-direction:column; gap:10px; padding:16px; background:var(--pv-surface); border:1px solid var(--pv-border); border-radius:12px; }
.pv-ud-cardhead { display:flex; flex-direction:row; align-items:center; gap:8px; flex:0 0 auto; }
.pv-ud-cardhead .a { font-size:13px; color:var(--pv-text); }
.pv-ud-cardhead .b { font-size:12px; font-family:Consolas, monospace; color:var(--pv-download-accent-text); }
.pv-ud-chips { flex:1 1 0; min-height:0; overflow-y:auto; display:flex; flex-direction:column; gap:8px; }
.pv-ud-chiplist { display:flex; flex-direction:column; gap:8px; flex:0 0 auto; }
.pv-ud-chip { display:flex; flex-direction:row; align-items:center; gap:8px; height:44px; flex:0 0 44px; padding:0 4px 0 12px; border-radius:8px; background:var(--pv-raised); }
.pv-ud-chip .who { flex:1 1 0; min-width:0; display:flex; flex-direction:column; justify-content:center; }
.pv-ud-chip .nm { font-size:12.5px; color:var(--pv-text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; line-height:16px; }
.pv-ud-chip .id { font-size:11px; font-family:Consolas, monospace; color:var(--pv-muted); line-height:14px; }
.pv-ud-chip .st { font-size:11px; font-family:Consolas, monospace; color:var(--pv-muted); white-space:nowrap; }
.pv-ud-chip .st[data-kind=in_progress] { color:var(--pv-download-accent-text); }
.pv-ud-chip .st[data-kind=failed] { color:var(--pv-download-danger-text); }
.pv-ud-chip .x { width:28px; height:28px; border:0; border-radius:14px; background:transparent; color:var(--pv-muted); display:inline-flex; align-items:center; justify-content:center; cursor:pointer; padding:0; }
.pv-ud-chip .x .q-icon { font-size:14px; }
.pv-ud-fav { flex:0 0 46px; height:46px; display:flex; flex-direction:row; align-items:center; gap:6px; padding:6px 8px 6px 12px; background:var(--pv-surface); border:1px solid var(--pv-border); border-radius:8px; }
.pv-ud-fav .q-icon { font-size:14px; color:var(--pv-download-accent-text); }
.pv-ud-fav .lab { font-size:11.5px; color:var(--pv-muted); }
.pv-ud-fav .num { font-size:13px; font-family:Consolas, monospace; color:var(--pv-download-accent-text); }
.pv-ud-fav .pv-ud-tbtn .q-icon { color:var(--pv-primary); font-size:18px; }
.pv-ud-runrow { flex:0 0 44px; height:44px; display:flex; flex-direction:row; gap:8px; }
.pv-ud-sq { flex:0 0 44px; width:44px; height:44px; border-radius:8px; border:1px solid var(--pv-border); background:var(--pv-raised); color:var(--pv-text); display:inline-flex; align-items:center; justify-content:center; cursor:pointer; padding:0; }
.pv-ud-sq .q-icon { font-size:18px; }
.pv-ud-sq:disabled { cursor:default; }
.pv-ud-type { background:var(--pv-raised); border-color:var(--pv-download-accent-text); color:var(--pv-download-accent-text); transition:background-color .12s, border-color .12s; }
.pv-ud-type:hover { background:var(--pv-accent-tint); }
.pv-ud-type[data-dim=true] { background:var(--pv-surface); border-color:var(--pv-border); color:var(--pv-text); }
.pv-ud-run-wrap { flex:1 1 0; min-width:0; height:44px; }
.pv-ud-run { width:100%; height:44px; border-radius:8px; border:1px solid var(--pv-border); background:#0096FA; color:#0b0b10; font:inherit; font-size:14px; display:inline-flex; align-items:center; justify-content:center; gap:8px; cursor:pointer; padding:0; }
.pv-ud-run .q-icon { font-size:18px; }
.pv-ud-run:disabled { background:var(--pv-surface); color:var(--pv-muted); opacity:1 !important; cursor:default; }
.pv-ud-band { flex:0 0 68px; height:68px; width:100%; padding:0; display:flex; flex-direction:column; gap:0; overflow:hidden; background:var(--pv-surface); border:1px solid var(--pv-border); border-radius:12px; }
.pv-ud-band[data-open=true] { border-color:#0096FA; }
.pv-ud-band-main { flex:1 1 0; min-height:0; padding:6px 10px; display:flex; flex-direction:column; gap:3px; justify-content:center; }
.pv-ud-sumband { flex:0 0 56px; height:56px; padding:0 16px; display:flex; flex-direction:row; align-items:center; gap:8px; background:var(--pv-raised); }
.pv-ud-sumband .cap { font-size:11.5px; color:var(--pv-muted); white-space:nowrap; }
.pv-ud-sumbox { flex:1 1 0; min-width:0; height:32px; display:flex; flex-direction:row; align-items:center; gap:6px; padding:0 8px; background:var(--pv-surface); border:1px solid var(--pv-border); border-radius:8px; }
.pv-ud-sumbox .k { font-size:11px; color:var(--pv-muted); white-space:nowrap; }
.pv-ud-sumbox .v { font-size:13px; font-family:Consolas, monospace; color:var(--pv-text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pv-ud-sumbox .v[data-danger=true] { color:var(--pv-download-danger-text); }
.pv-ud-hintrow { position:relative; cursor:pointer; }
.pv-ud-bmbox { display:flex; flex-direction:column; gap:10px; }
.pv-ud-bmbox .cap { font-size:13px; color:var(--pv-text); }
.pv-ud-bmbox .warn { font-size:11px; color:var(--pv-download-danger-text); }
.pv-ud-bmrow { display:flex; flex-direction:row; gap:4px; }
.pv-ud-bmrow .pv-ud-mode { height:36px; flex:1 1 0; }
.pv-ud-hr { height:1px; background:var(--pv-border); flex:0 0 1px; }
.pv-ud-band-top { display:flex; flex-direction:row; align-items:center; gap:8px; min-height:19px; }
.pv-ud-band-status { font-size:13px; font-weight:700; color:var(--pv-text); line-height:19px; flex:1 1 auto; min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pv-ud-bar { height:6px; flex:0 0 6px; border-radius:3px; background:var(--pv-raised); overflow:hidden; }
.pv-ud-bar > div { height:100%; background:var(--pv-download-accent-text); }
.pv-ud-bar[data-mode=indeterminate] > div { width:30% !important; animation:pv-ud-slide 1.2s linear infinite; }
.pv-ud-bar[data-mode=indeterminate][data-paused=true] > div { animation-play-state:paused; }
@keyframes pv-ud-slide { from { margin-left:-30%; } to { margin-left:100%; } }
.pv-ud-band-hint { display:flex; flex-direction:row; align-items:center; gap:4px; font-size:11px; color:var(--pv-muted); }
.pv-ud-band-hint .sum { flex:1 1 auto; font-size:11px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pv-ud-band-hint .q-icon { font-size:13px; }
.pv-ud-textbtn { min-height:28px; border:0; background:transparent; color:var(--pv-primary); font:inherit; font-size:12px; cursor:pointer; padding:2px 8px; border-radius:12px; }
"""


def local_stamp(value):
    """台帳の取得日は UTC で入っている。元は端末の時刻（naive）で書いていたので、表示は端末の時刻に直す。"""
    if not value:
        return value
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return value
    if moment.tzinfo is None:
        return value
    return moment.astimezone().replace(tzinfo=None).isoformat()


def _is_author_id(value) -> bool:
    return isinstance(value, str) and _AUTHOR_ID.fullmatch(value) is not None


class UnifiedDownloadView:
    """元の統合ダウンロード画面。実行はエンジンへ、細かい確認は詳細ダイアログの既存画面へ。"""

    def __init__(self, services, *, navigate=None, legacy_factory=None, on_open_preferences=None):
        self.services = services
        self.navigate = navigate
        self.legacy_factory = legacy_factory
        self.on_open_preferences = on_open_preferences
        self.client = ui.context.client
        self.active = True
        self.closed = False
        self.epoch = 0
        self.legacy = None            # 作品単位の既存画面（最初に開いたときに作る）
        self.legacy_open = False
        self._details_opener = None
        self.mode = "followed"
        self.authors: list[dict] = []
        self._band_author = None
        self.work_counts: dict[str, int] = {}
        self.targets: list[dict] = []
        self.query = ""
        self.favorite_only = False
        self.sort_key = "follow_order"
        self.sort_reverse = False
        self.page = 0
        self.target_type = "both"
        self.progress = U.RunProgress(())
        self.run_state = "idle"          # idle|running|paused|stopping（エンジンの state を写す）
        self.band_state = "idle"
        self.band_error = ""
        self.run_target_ids: list[str] = []
        self.run_started = None
        self.notice_text = ""
        self.resumable = None
        self._discard_dialog = None
        self._events: queue.SimpleQueue = queue.SimpleQueue()
        self._reload_task = None
        self.band_open = False
        self.band_height = BAND_CLOSED_H
        self.body_h = 0
        self.run_ended = None
        self.starting = False
        self._run_task = None
        self._displayed_handle = None
        self.bm_show, self.bm_hide = True, False
        self.bm_hierarchical = self.bm_work_folder = False
        self.unfollowed_view = None
        self._read_bookmark_layout()
        self._mirrored: set[str] = set()
        self._counts_at = float("-inf")
        self._counts_revision = 0
        self._counts_failed_revision = None
        self._counts_lock = asyncio.Lock()
        self._counts_task = None
        self._unsubscribe = None
        self._unsubscribe_following = None
        self._rows: dict[str, dict] = {}
        self._empty_author_row = None
        self._loaded = False
        self._author_load_error = False
        self._author_loading = self._starting()
        self._last_rate_stopped = bool(getattr(getattr(self.services, '_request_retry', None), '_rate_stopped', False))
        self.engine_error = ""
        if not self._starting():
            self._provision_engine()
        ui.add_css(CSS)
        self._build()
        self._subscribe()
        register_view_cleanup(self.client, self.close)
        self.sync_engine()
        self.render_all()
        self.refresh_resumable()
        self._timer = ui.timer(0.4, self.tick)
        self._first_load = ui.timer(0.05, self.reload, once=True)

    # ------------------------------------------------------------------ engine wiring
    def _starting(self):
        startup = getattr(self.services, "media_startup", None)
        return startup is not None and not startup.ready

    def finish_startup(self):
        self._provision_engine()
        self.render_all()
        self._schedule_reload(force_counts=True)

    def _provision_engine(self):
        """実行台帳とエンジンを開く（開くだけ。実行も通信もしない）。無ければ実行ボタンを塞ぐ。"""
        services = self.services
        if getattr(services, "batch_runs", None) is not None:
            return
        enable = getattr(services, "enable_batch_runs", None)
        if not callable(enable):
            self.engine_error = "unavailable"
            return
        try:
            enable()
        except Exception:
            self.engine_error = "unavailable"

    @property
    def engine(self):
        return getattr(self.services, "batch_runs", None)

    def _subscribe(self):
        subscribe = getattr(self.services, "subscribe_batch_events", None)
        if callable(subscribe):
            self._unsubscribe = subscribe(self._events.put)
        following = getattr(self.services, 'following_sync', None)
        if callable(getattr(following, 'subscribe_owner', None)):
            self._unsubscribe_following = subscribe_owner_on_loop(
                following, self._following_owner_changed)

    def _following_owner_changed(self, _epoch):
        # On first use the sync may commit after the download screen mounts.
        self._schedule_reload()

    def _adopt_active_run(self, handle):
        """Load the progress of the execution shown in this account's view."""
        run = self.engine.ledger.run(handle.run_id)
        if run is None:
            return
        rows = self.engine.ledger.authors(handle.run_id)
        ids = [row.author_id for row in rows]
        self._displayed_handle = handle
        self.run_target_ids = ids
        self.progress = U.RunProgress(ids)
        self.progress.kind = run.kind
        self.progress.state = run.state
        self.progress.done = sum(1 for row in rows if row.state in ("done", "failed", "skipped"))
        self.progress.failed_authors = {row.author_id for row in rows if row.state == 'failed'}
        self.progress.author_errors = {row.author_id: row.error_code for row in rows if row.state == 'failed'}
        self.progress.current = next((row.author_id for row in rows if row.state in ("listing", "downloading")), None)

    def refresh_resumable(self):
        engine = self.engine
        account = self._run_view_account()
        try:
            self.resumable = None if engine is None or account is None else engine.resumable_run(account)
            if (self.resumable is not None and self.resumable.kind == "bookmarks"
                    and self.resumable.account_id != self._verified_bookmark_account()):
                self.resumable = None
        except Exception:
            self.resumable = None
        self._render_band()

    # ------------------------------------------------------------------ building
    def _build(self):
        with ui.column().classes("pv-ud w-full gap-0").props(
                "data-testid=unified-download-view data-active=true data-mode=followed data-panel=false") as self.root:
            with ui.element("div").classes("pv-ud-header").props("data-testid=unified-header"):
                with ui.element("div").classes("pv-ud-header-left"):
                    ui.label("ダウンロード").classes("pv-ud-title")
                    ui.label("作者を選ぶか、IDを入れて実行します").classes("pv-ud-sub")
                with ui.element("div").classes("pv-ud-moderow"):
                    self.mode_buttons = {}
                    for key, label in (("followed", "フォロー中の作者"), ("bookmark", "マイブックマーク")):
                        selected = "true" if key == self.mode else "false"
                        button = ui.element("button").classes("pv-ud-mode pv-focus-ring").props(
                            f"type=button data-testid=unified-mode-{key} data-selected={selected} aria-pressed={selected}")
                        with button:
                            ui.label(label)
                        button.on("click", lambda _e, key=key: self.set_mode(key))
                        self.mode_buttons[key] = button
                with ui.element("div").classes("pv-ud-header-right"):
                    self.settings_button = secondary_button(
                        "設定を開く", self.on_open_preferences, outline=True, testid="unified-open-settings")
                    ui.label("作品単位で選ぶ →").classes("pv-ud-sub")
                    self.details_button = ui.element("button").classes("pv-ud-tbtn pv-focus-ring").props(
                        "type=button data-testid=unified-details-open")
                    self.details_button.props["aria-label"] = "作品単位で選ぶ（詳細）"
                    self.details_button.props["title"] = "作品単位の確認・IDから作品を確認・作者個別設定・未フォロー作者を確認"
                    with self.details_button:
                        ui.icon("tune")
                    self.details_button.on("click", lambda _e: self.open_details())
                    self.panel_toggle = ui.element("button").classes("pv-ud-panel-toggle pv-focus-ring").props(
                        "type=button data-testid=unified-panel-toggle aria-expanded=false title=対象と実行パネルの開閉")
                    with self.panel_toggle:
                        self.panel_label = ui.label("対象 0 人・実行").props("role=status aria-atomic=true")
                        self.panel_icon = ui.icon("chevron_right").props("aria-hidden=true")
                    self.panel_toggle.props["aria-labelledby"] = self.panel_label.html_id
                    self.panel_toggle.on("click", lambda: self._show_panel(not self.right.visible))
            with ui.element("div").classes("pv-ud-body").props("data-testid=unified-body"):
                self._build_left()
                self._build_right()
            self.panel_toggle.props["aria-controls"] = self.right.html_id
            self.right.set_visibility(False)
            self.root.on("keydown.escape", lambda: self._show_panel(False), js_handler="""e => {
                if (!e.defaultPrevented && e.currentTarget.dataset.panel === 'true'
                    && !document.querySelector('.q-menu, .q-dialog')) {
                    e.preventDefault(); e.stopPropagation(); emit();
                }
            }""")
            self._build_band()
            # The body can scroll below the viewport. Measure the available
            # space so opening and closing the progress summary keeps its threshold.
            ui.element("q-resize-observer").props("debounce=200").on(
                "resize", lambda e: self.on_body_size(e.args),
                js_handler=f"""() => {{
                    const root = document.getElementById('{self.root.html_id}');
                    if (!root) return;
                    const header = root.querySelector('.pv-ud-header');
                    const band = root.querySelector('.pv-ud-band');
                    const gaps = 2 * parseFloat(getComputedStyle(root).rowGap);
                    emit(Math.max(1, root.clientHeight - header.offsetHeight - band.offsetHeight - gaps));
                }}""")
        self._build_details_dialog()

    def _show_panel(self, opened):
        if self.closed or not self.active or opened == self.right.visible:
            return
        value = "true" if opened else "false"
        self.root.props["data-panel"] = value
        self.panel_toggle.props["aria-expanded"] = value
        self.panel_icon.props["name"] = "expand_less" if opened else "chevron_right"
        self.right.set_visibility(opened)
        target = self.panel_close if opened else self.panel_toggle
        self.client.run_javascript(f"requestAnimationFrame(() => document.getElementById('{target.html_id}')?.focus())")

    def _build_left(self):
        with ui.element("div").classes("pv-ud-left").props("data-testid=unified-left") as self.left:
            with ui.element("div").classes("pv-ud-pane").props("data-testid=unified-followed-pane") as self.followed_pane:
                with ui.element("div").classes("pv-ud-searchrow"):
                    self.search_input = ui.input(label="絞り込み（数字はID指定）").props(
                        "outlined dense clearable debounce=200 data-testid=unified-search").classes("pv-ud-search")
                    self.search_input.on_value_change(lambda e: self.set_query(e.value))
                    with ui.element("div").classes("pv-ud-note"):
                        self.count_label = ui.label("0 / 0 人").props("data-testid=unified-count")
                        self.prev_button = ui.element("button").classes("pv-ud-ibtn pv-focus-ring").props(
                            "type=button data-testid=unified-page-prev title=前の50人 aria-label=前の50人")
                        with self.prev_button:
                            ui.icon("arrow_back_ios_new")
                        self.prev_button.on("click", lambda _e: self.go_page(-1))
                        self.next_button = ui.element("button").classes("pv-ud-ibtn pv-focus-ring").props(
                            "type=button data-testid=unified-page-next title=次の50人 aria-label=次の50人")
                        with self.next_button:
                            ui.icon("arrow_forward_ios")
                        self.next_button.on("click", lambda _e: self.go_page(1))
                    self._build_tools()
                with ui.element("div").classes("pv-ud-idrow").props("data-testid=unified-id-row") as self.id_row:
                    self.id_row_text = ui.element("span")
                    self.id_row_button = ui.element("button").classes("pv-ud-textbtn pv-focus-ring").props(
                        "type=button data-testid=unified-id-add")
                    with self.id_row_button:
                        ui.label("対象に積む")
                    self.id_row_button.on("click", lambda _e: self.pick_from_id())
                self.id_row.set_visibility(False)
                with ui.element("div").classes("pv-ud-table"):
                    with ui.element("div").classes("pv-ud-thead").props("data-testid=unified-thead") as self.thead:
                        self.header_check = ui.element("div").classes("pv-ud-check pv-hit28").props(
                            "data-testid=unified-header-check data-state=empty role=checkbox tabindex=0 aria-checked=false aria-label=表示中の作者をまとめて選ぶ")
                        self.header_check.style("cursor:pointer")
                        self.header_check.on("click", lambda _e: self.toggle_header_check())
                        for key in ("space", "enter"):
                            self.header_check.on(f"keydown.{key}.prevent.stop", lambda _e: self.toggle_header_check())
                        with self.header_check:
                            self.header_check_icon = ui.icon("check")
                        ui.element("div").classes("pv-ud-star")
                        ui.label("作者名").classes("pv-ud-c-name")
                        ui.label("ID").classes("pv-ud-c-id")
                        ui.label("保存済み").classes("pv-ud-c-count")
                        ui.label("最後に取得した日").classes("pv-ud-c-last")
                    self.author_list = ui.element("div").classes("pv-ud-list").props("data-testid=unified-author-list")
            with ui.element("div").classes("pv-ud-bm").props("data-testid=unified-bookmark-pane") as self.bookmark_pane:
                self._build_bookmark_pane()
            self.bookmark_pane.set_visibility(False)

    def _build_bookmark_pane(self):
        """マイブックマーク面（元 bookmark_pane）: 含めるブックマーク / 保存方式 / 未フォロー作者を確認。"""
        with ui.element("div").classes("pv-ud-bmbox"):
            ui.label("対象の選び方はありません").classes("pv-ud-sub")
            self.bm_scope = ui.label().classes("pv-ud-sub").props("data-testid=unified-bm-scope")
            ui.label("含めるブックマーク").classes("cap")
            with ui.column().classes("gap-0"):
                self.bm_checks = {}
                for key, label in (("show", "公開ブックマーク"), ("hide", "非公開ブックマーク")):
                    box = ui.checkbox(label, value=(self.bm_show if key == "show" else self.bm_hide),
                                      on_change=lambda e, key=key: self.set_bm(key, bool(e.value))).props(
                        f"dense data-testid=unified-bm-{key}")
                    self.bm_checks[key] = box
            self.bm_hint = ui.label("含めるブックマークを1つ選びます").classes("warn").props("data-testid=unified-bm-hint")
            self.bm_hint.set_visibility(False)
            ui.element("div").classes("pv-ud-hr")
            ui.label("保存方式").classes("cap")
            with ui.element("div").classes("pv-ud-bmrow"):
                self.bm_buttons = {}
                for key, label in (("hier", "階層化（作者別フォルダ）"), ("flat", "フラット配置")):
                    button = ui.element("button").classes("pv-ud-mode pv-focus-ring").props(
                        f"type=button data-testid=unified-bm-{key} data-selected=false")
                    with button:
                        ui.label(label)
                    button.on("click", lambda _e, key=key: self.set_bm_layout(hierarchical=key == "hier"))
                    self.bm_buttons[key] = button
            self.bm_work_folder_box = ui.checkbox(
                "作品ごとのフォルダーを使う", value=self.bm_work_folder,
                on_change=lambda e: self.set_bm_layout(work_folder=bool(e.value))
                if bool(e.value) != self.bm_work_folder else None).props(
                "dense data-testid=unified-bm-work-folder")
            ui.element("div").classes("pv-ud-hr")
            self.bm_unfollowed_button = ui.element("button").classes("pv-ud-tbtn pv-focus-ring").props(
                "type=button data-testid=unified-bm-unfollowed")
            with self.bm_unfollowed_button:
                ui.icon("person_search")
                ui.label("未フォロー作者を確認")
            self.bm_unfollowed_button.on("click", lambda _e: self.on_unfollowed_click())
            self.bookmark_open_button = ui.element("button").classes("pv-ud-tbtn pv-focus-ring").props(
                "type=button data-testid=unified-bookmark-open")
            with self.bookmark_open_button:
                ui.icon("bookmarks")
                ui.label("ブックマークから作品を選ぶ")
            self.bookmark_open_button.on("click", lambda _e: self.open_details("bookmark"))
        self._render_bm_layout()

    def _build_tools(self):
        with ui.element("div").classes("pv-ud-tools").props("data-testid=unified-tools"):
            self.select_all_button = self._tool_button("check_box", "表示中を全部選ぶ", "unified-select-all",
                                                       self.select_all_shown)
            self.deselect_all_button = self._tool_button("check_box_outline_blank", "選択を全部外す",
                                                         "unified-deselect-all", self.deselect_all_shown)
            ui.element("div").classes("pv-ud-div")
            self.star_filter_button = self._tool_button("star_border", "☆のみ", "unified-star-only",
                                                        self.toggle_favorite_filter)
            ui.element("div").classes("pv-ud-grow")
            self.sort_button = ui.element("button").classes("pv-ud-sortbtn pv-focus-ring").props(
                "type=button data-testid=unified-sort")
            with self.sort_button:
                self.sort_label = ui.label(U.SORT_LABELS[self.sort_key])
                ui.icon("arrow_drop_down")
                with bind_menu_open_focus(ui.menu()).props("data-testid=unified-sort-menu") as self.sort_menu:
                    self.sort_items = {}
                    for key, label in U.SORT_LABELS.items():
                        item = ui.menu_item(label, on_click=lambda _e=None, key=key: self.set_sort(key)).props(
                            f"data-testid=unified-sort-{key}")
                        self.sort_items[key] = item
            self.asc_button = self._icon_button("arrow_upward", "unified-sort-asc", "昇順",
                                                lambda: self.set_sort_dir(False))
            self.desc_button = self._icon_button("arrow_downward", "unified-sort-desc", "降順",
                                                 lambda: self.set_sort_dir(True))

    def _tool_button(self, icon, text, testid, handler):
        button = ui.element("button").classes("pv-ud-tbtn pv-focus-ring").props(f"type=button data-testid={testid}")
        with button:
            self_icon = ui.icon(icon)
            ui.label(text)
        button.on("click", lambda _e: handler())
        button.icon = self_icon
        return button

    def _icon_button(self, icon, testid, title, handler):
        button = ui.element("button").classes("pv-ud-ibtn pv-focus-ring").props(
            f"type=button data-testid={testid} title={title} aria-label={title}")
        with button:
            ui.icon(icon)
        button.on("click", lambda _e: handler())
        return button

    def _build_right(self):
        with ui.element("div").classes("pv-ud-right").props(
                "data-testid=unified-right role=region aria-label=対象と実行") as self.right:
            with ui.element("div").classes("pv-ud-card pv-ud-target-card").props("data-testid=unified-target-card"):
                with ui.element("div").classes("pv-ud-cardhead"):
                    ui.label("この回の対象").classes("a")
                    self.target_count = ui.label("0 人").classes("b").props("data-testid=unified-target-count")
                    ui.element("div").classes("pv-ud-grow")
                    self.panel_close = self._icon_button("close", "unified-panel-close", "対象と実行を閉じる",
                                                         lambda: self._show_panel(False))
                self.chips = ui.element("div").classes("pv-ud-chips").props("data-testid=unified-targets")
                with self.chips:
                    self.targets_empty = ui.label("左の一覧でチェックすると、ここに積まれます").classes("pv-ud-empty").props(
                        "data-testid=unified-targets-empty")
                    self.chip_list = ui.element("div").classes("pv-ud-chiplist")
                    self.bookmark_chip = ui.element("div").classes("pv-ud-chip").props("data-testid=unified-chip-bookmark")
                    with self.bookmark_chip:
                        with ui.element("div").classes("who"):
                            ui.label("マイブックマーク（全体）").classes("nm")
                        ui.label("対象").classes("st").props("data-kind=in_progress")
                    self.bookmark_chip.set_visibility(False)
                self._chips = {}
            with ui.element("div").classes("pv-ud-fav").props("data-testid=unified-favorite-card"):
                ui.icon("star")
                ui.label("自動監視").classes("lab")
                self.favorite_count = ui.label("0 人").classes("num").props("data-testid=unified-favorite-count")
                ui.element("div").classes("pv-ud-grow")
                self.favorite_add_button = self._tool_button("playlist_add", "☆を対象にする",
                                                             "unified-favorite-add", self.add_favorites_to_targets)
            self.estimate = DownloadEstimatePanel(self.services)
            with ui.element("div").classes("pv-ud-runrow").props("data-testid=unified-runrow"):
                self.type_button = ui.element("button").classes("pv-ud-sq pv-focus-ring pv-ud-type").props(
                    "type=button data-testid=unified-type data-dim=false")
                with self.type_button:
                    self.type_icon = ui.icon(TYPE_ICONS[self.target_type])
                self.type_button.on("click", lambda _e: self.cycle_type())
                self.run_wrap = ui.element("div").classes("pv-ud-run-wrap")
                with self.run_wrap:
                    self.run_button = ui.element("button").classes("pv-ud-run pv-focus-ring").props(
                        "type=button data-testid=unified-run")
                    with self.run_button:
                        ui.icon("play_arrow")
                        self.run_label = ui.label("実行")
                self.run_button.on("click", lambda _e: self.run())
                self.pause_button = ui.element("button").classes("pv-ud-sq pv-focus-ring").props(
                    "type=button data-testid=unified-pause title=一時停止 aria-label=一時停止")
                with self.pause_button:
                    self.pause_icon = ui.icon("pause")
                self.pause_button.on("click", lambda _e: self.toggle_pause())
                self.stop_button = ui.element("button").classes("pv-ud-sq pv-focus-ring").props(
                    "type=button data-testid=unified-stop title=停止 aria-label=停止")
                with self.stop_button:
                    ui.icon("stop")
                self.stop_button.on("click", lambda _e: self.stop())

    def _build_band(self):
        """進捗帯: 閉じた 84px ⇔ 開いた 140px（上に「この回の記録」56px）。ダブルクリックと案内行のクリックで開閉。"""
        with ui.element("div").classes("pv-ud-band").props("data-testid=unified-band data-open=false") as self.band:
            self.sumband = ui.element("div").classes("pv-ud-sumband").props("data-testid=unified-sumband")
            with self.sumband:
                ui.label("この回の記録").classes("cap")
                self.box_values = {}
                for key, caption in (("start", "開始"), ("now", "進捗"), ("eta", "完了見込"), ("elapsed", "経過")):
                    with ui.element("div").classes("pv-ud-sumbox").props(f"data-testid=unified-box-{key}"):
                        ui.label(caption).classes("k")
                        self.box_values[key] = ui.label("").classes("v")
            self.sumband.set_visibility(False)
            self.band.on("dblclick", lambda _e: self.toggle_band(),
                         js_handler="e => { if (e.target.closest('button')) return; emit(); }")
            with ui.element("div").classes("pv-ud-band-main"):
                self._build_band_main()

    def _build_band_main(self):
        if True:
            with ui.element("div").classes("pv-ud-band-top"):
                self.band_status = ui.label("待機中").classes("pv-ud-band-status").props(
                    "data-testid=unified-band-status role=status")
                self.resume_button = ui.element("button").classes("pv-ud-textbtn pv-focus-ring").props(
                    "type=button data-testid=unified-resume")
                with self.resume_button:
                    ui.label("再開")
                self.resume_button.on("click", self.resume_interrupted)
                self.discard_button = ui.element("button").classes("pv-ud-textbtn pv-focus-ring").props(
                    "type=button data-testid=unified-discard")
                with self.discard_button:
                    ui.label("破棄")
                self.discard_button.on("click", lambda _e: self._confirm_discard_interrupted())
            self.bar = ui.element("div").classes("pv-ud-bar").props("data-testid=unified-bar data-mode=hidden")
            with self.bar:
                self.bar_fill = ui.element("div")
            self.hint_row = ui.element("div").classes("pv-ud-band-hint pv-ud-hintrow pv-hit28").props(
                f"data-testid=unified-band-hint-row role=button tabindex=0 aria-expanded=false "
                f"aria-controls=c{self.sumband.id} aria-label=ダウンロード進捗の詳細")
            with self.hint_row:
                self.band_summary = ui.label("").classes("sum").props("data-testid=unified-band-summary")
                self.hint_caret = ui.icon("keyboard_arrow_up")
                self.hint_text = ui.label("クリックで詳細を開く").props("data-testid=unified-band-hint")
            self.hint_row.on("click", lambda _e: self.toggle_band())
            for key in ("space", "enter"):
                self.hint_row.on(f"keydown.{key}.prevent.stop", lambda _e: self.toggle_band())

    def _build_details_dialog(self):
        with managed_dialog(focus_after_update=True).props("transition-duration=150 data-testid=unified-details-dialog") as self.dialog:
            with ui.card().classes("w-full").style(
                    "width:min(1100px,96vw);max-width:96vw;max-height:92vh;overflow-y:auto") as self.dialog_card:
                with ui.row().classes("w-full items-center"):
                    details_title = ui.label("作品単位で選ぶ（詳細）").classes("pv-library-heading")
                    self.dialog.props["aria-labelledby"] = details_title.html_id
                    ui.element("div").classes("pv-ud-grow")
                    ui.button(icon="close", color=None, on_click=self.close_details).classes('pv-hit28').props(
                        "flat round dense autofocus aria-label=閉じる data-testid=unified-details-close")
                # 従来画面の根は flex:1 1 0 なので、高さの決まった入れ物に入れる（無いと高さ 0 に潰れる）。
                self.dialog_body = ui.column().classes("w-full gap-0").style("height:min(78vh,820px);min-height:0")

        self.dialog.on("hide", self._restore_details_focus)

    # ------------------------------------------------------------------ the legacy (per-work) screens
    def _ensure_legacy(self):
        if self.legacy is None:
            with self.dialog_body:
                if self.legacy_factory is not None:
                    self.legacy = self.legacy_factory()
                else:
                    from .managed_download_view import ManagedDownloadView
                    self.legacy = ManagedDownloadView(
                        self.services, on_open_preferences=self.on_open_preferences)
        return self.legacy

    @property
    def managed(self):
        """作品単位の確認を持つ ManagedDownloadView（複数媒体のときは MediaDownloadView の中の 1 つ）。"""
        legacy = self.legacy
        if legacy is None:
            return None
        views = getattr(legacy, "views", None)
        return views.get("illustration") if isinstance(views, dict) else legacy

    def open_details(self, mode=None):
        if self.closed or self._starting():
            return False
        self._ensure_legacy()
        self._details_opener = self.bookmark_open_button if mode == "bookmark" else self.details_button
        self.legacy_open = True
        self._mirror_to_legacy()
        self._set_legacy_active()
        if mode in ("bookmark", "author"):
            managed = self.managed
            if managed is not None and hasattr(managed, "set_target_mode"):
                managed.set_target_mode(mode)
        self.dialog.open()
        return True

    def close_details(self):
        self.dialog.close()
        self._details_hidden()

    def _details_hidden(self):
        if self.legacy_open:
            self.legacy_open = False
            self._set_legacy_active()

    def _restore_details_focus(self):
        self._details_hidden()
        opener = self._details_opener or self.details_button
        if not self.closed and self.active and opener is not None:
            focus_after_dialog(self.client, f'#{opener.html_id}', dialog=self.dialog)

    def _set_legacy_active(self):
        if self.legacy is not None:
            self.legacy.set_active(self.active and self.legacy_open and not self.closed)

    def _mirror_to_legacy(self):
        """この回の対象とフォロー台帳の作者を、詳細の作品単位画面へ渡す（同じ作者で差分確認ができるように）。"""
        managed = self.managed
        if managed is None or not hasattr(managed, "author_targets"):
            return
        try:
            from ..author_download import AuthorTarget
            by_id = {str(a.get("user_id")): a for a in self.authors}

            def target(uid, name, origin):
                known = by_id.get(uid, {})
                favourite = known.get("is_favorite")
                return AuthorTarget(uid, str(name or uid)[:256], origin,
                                    is_favorite=None if not known else bool(favourite),
                                    follow_order=known.get("follow_order") if isinstance(known.get("follow_order"), int)
                                    and known.get("follow_order") >= 0 else None,
                                    account_id=known.get("account_id"))
            desired = {t["user_id"]: t for t in self.targets if _is_author_id(t["user_id"])}
            existing = tuple(managed.author_targets)
            # 詳細の中で自分で足した作者は残す。この画面が前に渡して、いまは外れた作者だけを外す。
            kept = tuple(a for a in existing if not (a.user_id in self._mirrored and a.user_id not in desired))
            have = {a.user_id for a in kept}
            added = tuple(target(uid, t["name"], t["origin"]) for uid, t in desired.items() if uid not in have)
            merged = kept + added
            managed._set_author_targets(merged)
            self._mirrored = set(desired)
            if not managed.follow_authors and self.authors:
                managed.follow_authors = tuple(target(str(a["user_id"]), a.get("name"), "follow")
                                               for a in self.authors if _is_author_id(str(a.get("user_id"))))
                managed._mirrored_favorite = self._save_mirrored_favorite
            managed._render_author_targets()
            managed._render_follow_list()
        except Exception:
            pass

    def _save_mirrored_favorite(self, author):
        """Use the same local account-scoped CAS as the source author row."""
        row = U.find_author(self.authors, author.user_id)
        if (self.closed or row is None or row.get('account_id') != author.account_id
                or bool(row.get('is_favorite')) != author.is_favorite):
            return False
        return self.toggle_favorite(author.user_id, displayed_author=row)

    # ------------------------------------------------------------------ data
    async def reload(self, *, force_counts=False):
        """作者表をフォロー台帳（ローカル）から読み直す。通信はしない。

        保存済み件数の集計は、保存完了や一括実行終了の通知がなければ
        直近 30 秒以内に読んだ値を使う。
        """
        if self.closed:
            return False
        snapshot = getattr(self.services, "unified_download_author_snapshot", None)
        read = getattr(self.services, "unified_download_authors", None)
        account = None
        first_load = not self._loaded
        if first_load:
            self._author_loading = True
            self._author_load_error = False
            self.render_list()
        try:
            if callable(snapshot):
                account, rows = await asyncio.to_thread(snapshot)
            else:
                rows = await asyncio.to_thread(read) if callable(read) else ()
        except Exception:
            if not self.closed:
                self._author_loading = False
                self._author_load_error = True
                self.render_list()
            return False
        if self.closed:
            return False
        previous_authors = list(self.authors)
        previous_account = getattr(self, 'author_snapshot_account', None)
        previous_error = self._author_load_error
        self._author_loading = False
        self._author_load_error = False
        self._replace_authors(rows, account)
        if self._starting():
            self._loaded = True
            self.render_all()
            return True
        identify = getattr(self.services, "_confirm_bookmark_run_account", None)
        if callable(identify):
            try:
                await identify()
            except Exception:
                pass  # Keep the history hidden until the reader is verified.
            if self.closed:
                return False
        counts_changed = await self._read_saved_counts(force=force_counts)
        if self.closed:
            return False
        self._loaded = True
        engine_changed = self.sync_engine()
        prev_resumable = self.resumable
        self.refresh_resumable()
        prev_layout = (self.bm_hierarchical, self.bm_work_folder)
        self.refresh_bookmark_layout()
        authors_changed = (
            first_load or previous_error or previous_account != account
            or self.authors != previous_authors
        )
        if (authors_changed or counts_changed or engine_changed
                or self.resumable != prev_resumable
                or (self.bm_hierarchical, self.bm_work_folder) != prev_layout):
            self.render_all()
        return True

    def _settled_save_revision(self):
        revision = getattr(self.services, 'settled_managed_save_revision', None)
        return revision() if callable(revision) else None

    async def _read_saved_counts(self, *, force=False, after_save=False):
        counts = getattr(self.services, 'saved_author_counts', None)
        async with self._counts_lock:
            if self.closed or not callable(counts):
                return False
            revision = self._settled_save_revision()
            changed = revision is not None and revision != self._counts_revision
            if after_save and (not changed or revision == self._counts_failed_revision):
                return False
            if not (force or changed) and time.monotonic() - self._counts_at < 30.0:
                return False
            from ..crash_evidence import record_startup_phase
            record_startup_phase('author_counts_begin')
            try:
                work_counts = dict(await asyncio.to_thread(counts))
            except Exception:
                record_startup_phase('author_counts_interrupted')
                self._counts_failed_revision = revision
                return False
            record_startup_phase('author_counts_end', authors=len(work_counts))
            if self.closed:
                return False
            self.work_counts = work_counts
            self._counts_at = time.monotonic()
            if revision is not None:
                self._counts_revision = revision
            self._counts_failed_revision = None
            return True

    async def _refresh_counts_after_save(self):
        if await self._read_saved_counts(after_save=True) and self.active:
            self.render_list()

    async def refresh_counts_after_verification(self):
        if not self.closed and await self._read_saved_counts(force=True) and self.active:
            self.render_list()

    def apply_authors(self, rows):
        self._replace_authors(rows, None)
        self._loaded = True
        self.page = 0
        self.render_all()

    def _replace_authors(self, rows, account):
        self._band_author = None
        previous = ({str(row['user_id']): row for row in self.authors}
                    if getattr(self, 'author_snapshot_account', None) == account else {})
        self.author_snapshot_account = account
        self.authors = []
        for row in rows:
            old = previous.get(str(row['user_id']))
            self.authors.append(old if old == row else dict(row))

    # ------------------------------------------------------------------ state queries
    def shown_authors(self):
        shown = U.filter_authors(self.authors, self.query)
        if self.favorite_only:
            shown = [a for a in shown if a.get("is_favorite")]
        return U.sort_authors(shown, self.work_counts, self.sort_key, self.sort_reverse)

    def page_count(self, total=None):
        total = len(self.shown_authors()) if total is None else total
        return max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)

    def window(self):
        shown = self.shown_authors()
        pages = self.page_count(len(shown))
        self.page = min(max(self.page, 0), pages - 1)
        start = self.page * PAGE_SIZE
        return shown, shown[start:start + PAGE_SIZE], pages

    @property
    def running(self):
        return self.run_state != "idle"

    def target_ids(self):
        return [str(t["user_id"]) for t in self.targets]

    def header_check_state(self):
        shown = {str(a["user_id"]) for a in self.window()[1]}
        if not shown:
            return "empty"
        n = len(shown & set(self.target_ids()))
        return "empty" if n == 0 else "all" if n == len(shown) else "partial"

    def run_block_reason(self):
        """実行できない理由（できるなら ""）。"""
        if self._starting():
            return "保存データの確認後に実行できます"
        if self.running:
            return "実行中です"
        if self.starting:
            return "開始しています"
        policy = getattr(self.services, '_request_retry', None)
        if getattr(policy, '_rate_stopped', False):
            from .network_stop_message import PROCESS_RATE_STOP_MESSAGE
            return PROCESS_RATE_STOP_MESSAGE
        if self.mode == "bookmark":
            if not (self.bm_show or self.bm_hide):
                return "含めるブックマークを1つ選びます"
            if self.engine is None or not callable(getattr(self.services, "start_bookmark_run", None)):
                return "一括実行の準備ができていません（保存先を設定してください）"
            if self._download_busy():
                return "いまダウンロードが走っています。終わってから実行してください"
            return ""
        if not self.targets:
            return NEED_TARGET
        if self.engine is None:
            return "一括実行の準備ができていません（保存先とフォロー中リストの同期を設定してください）"
        if self._download_busy():
            return "いまダウンロードが走っています。終わってから実行してください"
        return ""

    def _download_busy(self):
        active = getattr(self.services, "batch_run_active", None)
        try:
            return bool(callable(active) and active())
        except Exception:
            return False

    # ------------------------------------------------------------------ actions (left)
    def set_mode(self, mode):
        if self.closed or mode not in ("followed", "bookmark") or self.running:
            return False
        if mode == "bookmark":
            self.refresh_bookmark_layout()
            if (self._verified_bookmark_account() is None
                    and (self._reload_task is None or self._reload_task.done())):
                self._schedule_reload()
        if mode != self.mode:
            self.mode = mode
            self.root.props["data-mode"] = mode
            self.root.update()
            self.sync_engine()
            self.refresh_resumable()
            self.render_all()
        return True

    def set_query(self, value):
        self.query = str(value or "")
        self.page = 0
        self.render_list()
        self._render_id_row()

    def set_sort(self, key):
        if key not in U.SORT_LABELS:
            return False
        self.sort_key = key
        if key in ("work_count", "favorite"):
            self.sort_reverse = key == "work_count"
            self._render_sort_dir()
        self.page = 0
        self.sort_label.set_text(U.SORT_LABELS[key])
        self.render_list()
        return True

    def set_sort_dir(self, reverse):
        self.sort_reverse = bool(reverse)
        self.page = 0
        self._render_sort_dir()
        self.render_list()

    def toggle_favorite_filter(self):
        self.favorite_only = not self.favorite_only
        self.page = 0
        self._render_tools()
        self.render_list()

    def go_page(self, delta):
        self.page += int(delta)
        self.render_list()

    def select_all_shown(self):
        if self.running:
            return
        self.targets = U.add_targets_bulk(self.targets, self.window()[1])
        self.after_targets_changed()

    def deselect_all_shown(self):
        if self.running:
            return
        self.targets = U.remove_targets_bulk(self.targets, [a["user_id"] for a in self.window()[1]])
        self.after_targets_changed()

    def toggle_header_check(self):
        if self.header_check_state() == "all":
            self.deselect_all_shown()
        else:
            self.select_all_shown()

    def toggle_pick(self, user_id):
        if self.running:
            return
        uid = str(user_id)
        if uid in self.target_ids():
            self.targets = U.remove_target(self.targets, uid)
            self.after_targets_changed(removed=uid)
        else:
            author = U.find_author(self.authors, uid) or {"user_id": uid, "name": uid}
            self.targets, added = U.add_target(self.targets, author, "follow")
            self.after_targets_changed(added=self.targets[-1] if added else None)

    def drop_target(self, user_id):
        if self.running:
            return
        self.targets = U.remove_target(self.targets, user_id)
        self.after_targets_changed(removed=str(user_id))

    def pick_from_id(self):
        uid = U.normalize_query(self.query)
        if self.running or not _is_author_id(uid):
            self.set_notice("作者IDは先頭が0でない数字（最大20桁）で入力してください")
            return False
        known = U.find_author(self.authors, uid)
        author = known or {"user_id": uid, "name": f"ID {uid}"}
        self.targets, added = U.add_target(self.targets, author, "follow" if known else "id")
        if not added:
            self.set_notice(f"{author.get('name')} は既に対象に入っています。")
        self.after_targets_changed(added=self.targets[-1] if added else None)
        return added

    def add_favorites_to_targets(self):
        favourites = [a for a in self.authors if a.get("is_favorite")]
        if self.running:
            return False
        if not favourites:
            self.set_notice("☆の付いた作者がいません。")
            return False
        self.targets = U.add_targets_bulk(self.targets, favourites)
        self.after_targets_changed()
        return True

    def toggle_favorite(self, user_id, *, displayed_author=None):
        uid = str(user_id)
        author = U.find_author(self.authors, uid)
        if displayed_author is not None and displayed_author is not author:
            self.set_notice("作者一覧が更新されました。表示中の行でもう一度操作してください。")
            return False
        if author is None:
            return False
        expected = bool(author.get("is_favorite"))
        want = not expected
        try:
            changed = self.services.set_favourite(uid, want, account_id=author.get("account_id"),
                                                  expected=expected)
        except Exception:
            changed = False
        if not changed:
            self.set_notice("☆を保存できませんでした。ダウンロード画面を再読込してください。")
            return False
        author["is_favorite"] = want
        self.render_list() if self.favorite_only else self._update_row(uid)
        self._render_favorite_card()
        return True

    def cycle_type(self):
        if self.running:
            return
        self.target_type = TYPE_CYCLE[(TYPE_CYCLE.index(self.target_type) + 1) % len(TYPE_CYCLE)]
        self.type_button.props["data-dim"] = "true"
        self.type_button.update()
        self.render_controls()
        self._render_band()
        with self.root:
            ui.timer(0.12, self._type_restore, once=True)

    def _type_restore(self):
        if not self.closed:
            self.type_button.props["data-dim"] = "false"
            self.type_button.update()

    def set_notice(self, text):
        self.notice_text = text
        self._render_band()

    def after_targets_changed(self, *, added=None, removed=None):
        """added / removed: 1 件だけ増減したときはチップを 1 つだけ足す・消す（数百人でも重くしない）。"""
        self._sync_marks()
        self._render_id_row()
        if (added is None and removed is None) or len(self.targets) > 400 or getattr(self, "_chip_overflow", False):
            self.render_targets()
        else:
            if removed is not None:
                entry = self._chips.pop(removed, None)
                if entry is not None:
                    entry["row"].delete()
            if added is not None and str(added["user_id"]) not in self._chips and self.mode == "followed":
                with self.chip_list:
                    self._chip(added)
            self._targets_render_key = self._current_targets_render_key()
            self._sync_target_header()
        self.render_controls()
        if self.legacy_open:
            self._mirror_to_legacy()

    # ------------------------------------------------------------------ actions (run)
    async def run(self):
        if self.mode == "bookmark":
            if self.run_block_reason():
                self.set_notice(self.run_block_reason())
                return False
            self._run_task = asyncio.ensure_future(self.run_bookmarks())
            return True
        reason = self.run_block_reason()
        if reason:
            self.set_notice(reason if reason != NEED_TARGET else "")
            return False
        ids = [uid for uid in self.target_ids() if _is_author_id(uid)]
        if not ids:
            return False
        reader = getattr(self.services, 'live_client', None)
        self.starting = True
        self.render_controls()
        try:
            eligible_ids = set(ids)
            chosen = [target for target in self.targets if str(target["user_id"]) in eligible_ids]
            accounts = {target.get("account_id") for target in chosen if target["origin"] == "follow"}
            if len(accounts) > 1 or None in accounts:
                raise AccountMismatch()
            account_id = next(iter(accounts), None)
            if account_id is None and any(target["origin"] != "id" for target in chosen):
                raise AccountMismatch()
            handle = await asyncio.to_thread(
                self.services.start_batch_run, tuple(ids), origin="id" if account_id is None else "manual",
                target_type=self.target_type, account_id=account_id or self._history_account())
        except AccountMismatch:
            self.set_notice("同期先アカウントを確認できません。ダウンロード画面を再読込してください。")
            return False
        except Exception as exc:
            from .network_stop_message import refusal_kind, refusal_message
            self.set_notice(refusal_message(exc) if refusal_kind(exc) else
                            "開始できませんでした。設定を確認してください。"
                            if not isinstance(exc, RuntimeError) else "いまダウンロードが走っています。終わってから実行してください。")
            return False
        finally:
            self.starting = False
            if not self.closed:
                self.render_controls()
        if self.closed or getattr(self.services, 'live_client', None) is not reader:
            return False
        self._displayed_handle = handle
        self.run_target_ids = ids
        self.progress = U.RunProgress(ids)
        self.progress.state = "running"
        self.run_started = datetime.now()
        self.run_ended = None
        self.run_state = "running"
        self.band_state, self.band_error, self.notice_text = "running", "", ""
        self.resumable = None
        self.refresh_chip_status()
        self.render_controls()
        self._render_band()
        return True

    async def run_bookmarks(self):
        """「マイブックマーク」の実行: 一覧を取り直し（取得停止ゲートの内側）、選んだ公開/非公開を保存する。"""
        from ..bookmark_run import VISIBILITY_ROWS
        reason = self.run_block_reason()
        if reason:
            self.set_notice(reason)
            return False
        chosen = [v for v, on in (("show", self.bm_show), ("hide", self.bm_hide)) if on]
        reader = getattr(self.services, "live_client", None)
        self.starting = True
        self.render_controls()
        try:
            handle = await self.services.start_bookmark_run(
                tuple(chosen), origin="manual", target_type=self.target_type,
                expected_account=self._run_view_account())
        except Exception as exc:
            self.starting = False
            from .network_stop_message import refusal_kind, refusal_message
            self.set_notice(refusal_message(exc) if refusal_kind(exc) else
                            "いまダウンロードが走っています。終わってから実行してください。"
                            if isinstance(exc, RuntimeError) and "active" in str(exc)
                            else "開始できませんでした。設定を確認してください。")
            self.render_controls()
            return False
        self.starting = False
        if self.closed or getattr(self.services, "live_client", None) is not reader:
            return False
        self._displayed_handle = handle
        ids = [VISIBILITY_ROWS[v] for v in chosen]
        self.run_target_ids = ids
        self.progress = U.RunProgress(ids)
        self.progress.kind = "bookmarks"
        self.progress.state = "running"
        self.run_started = datetime.now()
        self.run_ended = None
        self.run_state = "running"
        self.band_state, self.band_error, self.notice_text = "running", "", ""
        self.resumable = None
        self.refresh_chip_status()
        self.render_controls()
        self._render_band()
        return True

    # ---- the bookmark pane ---------------------------------------------------------------------
    def _read_bookmark_layout(self):
        read = getattr(self.services, "bookmark_layout", None)
        try:
            layout = read() if callable(read) else {}
        except Exception:
            layout = {}
        self.bm_hierarchical = bool(layout.get("hierarchical", False))
        self.bm_work_folder = bool(layout.get("work_folder", False))

    def _render_bm_layout(self):
        self.bm_buttons["hier"].props["data-selected"] = "true" if self.bm_hierarchical else "false"
        self.bm_buttons["flat"].props["data-selected"] = "false" if self.bm_hierarchical else "true"
        for button in self.bm_buttons.values():
            button.update()
        if self.bm_work_folder_box.value != self.bm_work_folder:
            self.bm_work_folder_box.set_value(self.bm_work_folder)

    def refresh_bookmark_layout(self):
        if self.closed:
            return
        self._read_bookmark_layout()
        self._render_bm_layout()
        self._render_band()

    def set_bm(self, which, value):
        if which not in ("show", "hide") or self.running:
            return False
        if which == "show":
            self.bm_show = bool(value)
        else:
            self.bm_hide = bool(value)
        self.bm_hint.set_visibility(not (self.bm_show or self.bm_hide))
        self.render_controls()
        self._render_band()
        return True

    def set_bm_layout(self, *, hierarchical=None, work_folder=None):
        """作者別配置と作品ごとのフォルダーをそれぞれの設定へ書く。"""
        setter = getattr(self.services, "set_bookmark_layout", None)
        if not callable(setter):
            self.set_notice("保存方式を変更できません（設定の保存先がありません）。")
            return False
        try:
            setter(hierarchical=hierarchical, work_folder=work_folder)
        except Exception:
            self.set_notice("保存方式を保存できませんでした。")
        self._read_bookmark_layout()
        self._render_bm_layout()
        self._render_band()
        return True

    def on_unfollowed_click(self):
        self.open_unfollowed()

    def open_unfollowed(self):
        """「未フォロー作者を確認」: 従来のダイアログ（代表作つき・その場でフォロー）をそのまま開く。"""
        if self.closed:
            return False
        if self._starting():
            return False
        if self.unfollowed_view is None:
            from .unfollowed_authors_view import UnfollowedAuthorsView
            with self.client:
                self.unfollowed_view = UnfollowedAuthorsView(self.services)
        self.unfollowed_view.show()
        return True

    async def toggle_pause(self):
        return await self._control_run(pause=True)

    async def stop(self):
        return await self._control_run(pause=False)

    async def _control_run(self, *, pause):
        engine = self.engine
        handle = self._displayed_handle
        account = self._run_view_account()
        if engine is None or handle is None or (account is not None and handle.account_id != account):
            return False
        reader = getattr(self.services, "live_client", None)

        def control():
            if account is None:
                AccountScope(handle.account_id, reader).verify_current(self.services)
            status = engine.status(handle)
            if status is None:
                return False
            if pause:
                return engine.resume(handle) if status[0] == "paused" else engine.pause(handle)
            return engine.stop(handle)

        try:
            changed = await asyncio.to_thread(control)
        except AccountMismatch:
            return False
        if not self.closed:
            self.sync_engine()
            self.render_controls()
        return changed

    def _history_account(self):
        accounts = {row.get("account_id") for row in self.authors}
        if not accounts:
            return getattr(self, "author_snapshot_account", None)
        return next(iter(accounts)) if len(accounts) == 1 else None

    def _verified_bookmark_account(self):
        reader = getattr(self.services, "live_client", None)
        return observed_account(reader)

    def _run_view_account(self):
        observed = self._verified_bookmark_account()
        if self.mode == "bookmark":
            return observed
        return self._history_account() or observed

    async def resume_interrupted(self):
        resume = getattr(self.services, "resume_batch_run", None)
        offered = self.resumable
        if (not callable(resume) or self.running or self.starting or offered is None
                or offered.account_id != self._run_view_account()):
            return False
        reader = getattr(self.services, "live_client", None)
        self.starting = True
        self.render_controls()
        try:
            handle = await resume(offered.handle)
        except AccountMismatch:
            self.set_notice("表示した実行とアカウントを確認できません。ダウンロード画面を再読込してください。")
            return False
        except Exception:
            self.set_notice("再開できませんでした。")
            return False
        finally:
            self.starting = False
            self.render_controls()
        if (self.closed or getattr(self.services, "live_client", None) is not reader
                or handle.account_id != self._run_view_account()):
            return False
        self._adopt_active_run(handle)
        self.refresh_chip_status()  # a resumed run has a new target set and progress
        self.run_started = datetime.now()
        self.run_ended = None
        self.resumable = None
        self.band_state = "running"
        self.sync_engine()
        return True

    async def _confirm_discard_interrupted(self):
        offered = self.resumable
        if (self.closed or not self.active or self.running or self.starting or offered is None
                or self._discard_dialog is not None or offered.account_id != self._run_view_account()):
            return
        with self.client:
            with managed_dialog(return_focus=self.discard_button) as dialog, dialog_card():
                heading = ui.label("この実行を破棄しますか？").classes('pv-dialog-title')
                dialog.props['aria-labelledby'] = heading.html_id
                ui.label("残りを再開できなくなります。")
                with dialog_actions():
                    secondary_button("キャンセル", lambda: dialog.submit(False)).props('autofocus')
                    danger_button("破棄", lambda: dialog.submit(True))
        self._discard_dialog = dialog
        try:
            confirmed = await dialog
        finally:
            self._discard_dialog = None
            if not dialog.is_deleted:
                dialog.delete()

        current = self.resumable
        if (confirmed is True and not self.closed and self.active and not self.running
                and current is not None and current.handle == offered.handle):
            await self.discard_interrupted()

    async def discard_interrupted(self):
        discard = getattr(self.services, "discard_batch_run", None)
        offered = self.resumable
        if (self.starting or offered is None or not callable(discard)
                or offered.account_id != self._run_view_account()):
            return False
        self.starting = True
        self.render_controls()
        try:
            await asyncio.to_thread(discard, offered.handle)
        except AccountMismatch:
            self.set_notice("表示した実行とアカウントを確認できません。ダウンロード画面を再読込してください。")
            return False
        except Exception:
            self.set_notice("破棄できませんでした。")
            return False
        finally:
            self.starting = False
            if not self.closed:
                self.render_controls()
        if self.closed:
            return False
        if self.resumable is offered:
            self.resumable = None
            self._render_band()
        return True

    # ------------------------------------------------------------------ engine → screen
    def tick(self):
        """0.4 秒ごと: エンジンの進捗イベントを取り込み、状態を画面へ写す。UI スレッドで呼ぶ。"""
        if self.closed or not self.active:
            return
        self.estimate.update()
        if not self._starting() and self._loaded and (self._counts_task is None or self._counts_task.done()):
            revision = self._settled_save_revision()
            if revision is not None and revision not in (self._counts_revision, self._counts_failed_revision):
                self._counts_task = asyncio.create_task(self._refresh_counts_after_save())
        rate_stopped = bool(getattr(getattr(self.services, '_request_retry', None), '_rate_stopped', False))
        if rate_stopped != getattr(self, '_last_rate_stopped', False):
            self._last_rate_stopped = rate_stopped
            self.render_list()
            self.render_controls()
        changed = False
        dirty_chips = set()
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            handle = event.get("handle")
            if handle is None or handle.account_id != self._run_view_account():
                continue
            if handle != self._displayed_handle:
                if event.get("event") != "run_start" or self._displayed_handle is not None and self.running:
                    continue
                self._adopt_active_run(handle)
            before_current = self.progress.current
            before_done = self.progress.done
            before_completed = self.progress.completed
            self.progress.apply(event)
            dirty_chips.update(uid for uid in (before_current, self.progress.current,
                                                event.get("author_id")) if uid is not None)
            dirty_chips.update(self.progress.target_ids[before_done:self.progress.done])
            if self.progress.completed != before_completed:
                dirty_chips.update(self._chips)
            changed = True
            if event.get("event") == "run_end":
                self.run_ended = datetime.now()
                self.band_state = str(event.get("outcome", "done"))
                self.band_error = str(event.get("error_code") or "")
                self._after_run_end()
        if self.sync_engine() or changed:
            self.refresh_chip_status(dirty_chips)
            self.render_controls()
            if changed:
                self._render_band()
        if self.band_open and self.running:
            self.render_band_boxes()

    def sync_engine(self):
        """エンジンの state を画面の run_state へ。変わったら True。"""
        engine = self.engine
        account = self._run_view_account()
        active = None if engine is None or account is None else engine.active_run(account)
        before = (self.run_state, self.band_state)
        if active is not None and active != self._displayed_handle:
            self._adopt_active_run(active)
        status = engine.status(active) if active is not None else None
        self.run_state = status[0] if status is not None else "idle"
        if status is not None:
            self.band_state = self.run_state
            self.progress.state = self.run_state
            self.progress.pause_reason = status[1]
        elif self._displayed_handle is not None and self._displayed_handle.account_id != account:
            self._displayed_handle = None
            self.progress = U.RunProgress(())
            self.run_target_ids = []
            self.band_state, self.band_error = "idle", ""
        elif self.band_state == "unconfirmed" or (
                before[0] != "idle" and self.band_state in ("running", "paused", "stopping")):
            if self.run_ended is None:
                self.run_ended = datetime.now()
            self.band_state = self._ledger_outcome() or "unconfirmed"
            if self.band_state != "unconfirmed" or before[0] != "idle":
                self._after_run_end()
        if (self.run_state, self.band_state) != before:
            self._render_band()
            return True
        return False

    def _ledger_outcome(self):
        try:
            engine = self.engine
            run = engine.ledger.run(self._displayed_handle.run_id)
            if run.state == "interrupted" and run.error_code == "bookmark_account_mismatch":
                self.band_error = run.error_code
                return "interrupted"
            if run.state == "failed":
                self.band_error = run.error_code
            return {"interrupted": "stopped"}.get(run.state, run.state if run.state in ("done", "stopped", "failed") else None)
        except Exception:
            return None

    def _after_run_end(self):
        """実行が終わった: 作者表（最後に取得した日・保存済み）を読み直し、再開の提示を確かめる。"""
        self.refresh_resumable()
        self._schedule_reload(force_counts=True)

    def _schedule_reload(self, force_counts=False):
        if self.closed:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reload_task = asyncio.ensure_future(self.reload(force_counts=force_counts))

    # ------------------------------------------------------------------ rendering
    def render_all(self):
        if self.closed:
            return
        followed = self.mode == "followed"
        for key, button in self.mode_buttons.items():
            selected = "true" if key == self.mode else "false"
            button.props["data-selected"] = selected
            button.props["aria-pressed"] = selected
            if self.running:
                button.props["disabled"] = True
            else:
                button.props.pop("disabled", None)
            button.update()
        self.followed_pane.set_visibility(followed)
        self.bookmark_pane.set_visibility(not followed)
        self._render_tools()
        self._render_sort_dir()
        self._render_id_row()
        self.render_list()
        self.render_targets()
        self._render_favorite_card()
        self.render_controls()
        self._render_band()

    def _set_disabled(self, element, disabled):
        disabled = bool(disabled)
        has_disabled = bool(element.props.get("disabled"))
        if has_disabled == disabled:
            return
        if disabled:
            element.props["disabled"] = True
        else:
            element.props.pop("disabled", None)
        element.update()

    def _render_tools(self):
        pressed = "true" if self.favorite_only else "false"
        self.star_filter_button.props["data-on"] = pressed
        self.star_filter_button.props["aria-pressed"] = pressed
        self.star_filter_button.icon.props["name"] = "star" if self.favorite_only else "star_border"
        self.star_filter_button.icon.update()
        self.star_filter_button.update()

    def _render_sort_dir(self):
        for button, active in ((self.asc_button, not self.sort_reverse), (self.desc_button, self.sort_reverse)):
            pressed = "true" if active else "false"
            button.props["data-on"] = pressed
            button.props["aria-pressed"] = pressed
        self.asc_button.update()
        self.desc_button.update()

    def _render_id_row(self):
        if not U.is_id_query(self.query):
            self.id_row.set_visibility(False)
            return
        uid = U.normalize_query(self.query)
        known = U.find_author(self.authors, uid)
        self.id_row_text.text = (f"フォロー中の {known['name']} です（ID: {uid}）" if known
                                 else f"ID {uid} を対象にする（フォロー中にはいません）")
        self.id_row_text.update()
        self.id_row.set_visibility(True)

    def render_list(self):
        if self.closed:
            return
        shown, window, pages = self.window()
        chosen = set(self.target_ids())
        visible = {str(author['user_id']): author for author in window}
        for uid, entry in tuple(self._rows.items()):
            if visible.get(uid) is not entry['author']:
                entry['row'].delete()
                del self._rows[uid]
        with self.author_list:
            if not window and self._loaded and not self._author_loading and not self._author_load_error and (self.authors or self.author_snapshot_account is None):
                message = ("フォロー中の作者がまだ取り込まれていません。設定の「フォロー中リストの同期」を実行してください。"
                           if not self.authors else "条件に合う作者はいません。")
                policy = getattr(self.services, '_request_retry', None)
                if not self.authors and getattr(policy, '_rate_stopped', False):
                    from .network_stop_message import PROCESS_RATE_STOP_MESSAGE
                    message = PROCESS_RATE_STOP_MESSAGE
                if self._empty_author_row is None:
                    self._empty_author_row = ui.label(message).classes("pv-ud-empty").props("data-testid=unified-empty")
                else:
                    self._empty_author_row.set_text(message)
            elif self._empty_author_row is not None:
                self._empty_author_row.delete()
                self._empty_author_row = None
            children = self.author_list.default_slot.children
            for index, (uid, author) in enumerate(visible.items()):
                if uid not in self._rows:
                    self._row(author, uid in chosen)
                entry = self._rows[uid]
                if children[index] is not entry['row']:
                    entry['row'].move(target_index=index)
                entry['count'].set_text(self._count_text(uid))
        self._rows = {uid: self._rows[uid] for uid in visible}
        total = len(shown)
        if self._author_loading:
            note = '作者一覧を読み込み中…'
        elif self._author_load_error:
            note = '作者一覧を読み込めません。再度開いてください。'
        elif total == 0:
            note = f"0 / {len(self.authors)} 人"
        else:
            start = self.page * PAGE_SIZE
            note = f"{start + 1}-{start + len(window)} / {total} 人"
            if total != len(self.authors):
                note += f"（全{len(self.authors)}人中）"
            if pages > 1:
                note += f"　{self.page + 1} / {pages} ページ"
        self.count_label.set_text(note)
        for button, disabled in ((self.prev_button, self.page <= 0), (self.next_button, self.page >= pages - 1)):
            button.set_visibility(pages > 1)
            self._set_disabled(button, disabled)
        self._sync_marks()

    def _count_text(self, uid):
        if getattr(self.services, "media_startup", None) is not None and self._counts_at == float("-inf"):
            return "—"
        return str(self.work_counts.get(uid, 0))

    def _row(self, author, picked):
        uid = str(author["user_id"])
        row = ui.element("div").classes("pv-ud-row pv-focus-ring").props(
            f"data-testid=unified-author-row data-user-id={uid} data-picked={'true' if picked else 'false'} "
            f"role=checkbox tabindex=0 aria-checked={'true' if picked else 'false'}")
        with row:
            check = ui.element("div").classes("pv-ud-check").props("data-testid=unified-row-check")
            with check:
                icon = ui.icon("check")
            icon.set_visibility(picked)
            star = ui.element("div").classes("pv-ud-star pv-hit28").props(
                f"data-testid=unified-row-star data-on={'true' if author.get('is_favorite') else 'false'} "
                f"role=button tabindex=0 aria-pressed={'true' if author.get('is_favorite') else 'false'}")
            star.props["aria-label"] = "☆自動監視の切り替え"
            with star:
                star_icon = ui.icon("star" if author.get("is_favorite") else "star_border")
            toggle_star = lambda _e: self.toggle_favorite(uid, displayed_author=author)
            star.on("click.stop", toggle_star)
            for key in ("space", "enter"):
                star.on(f"keydown.{key}.prevent.stop", toggle_star)
            name = str(author.get("name") or uid)
            name_label = ui.label(name).classes("pv-ud-c-name")
            name_label.props["title"] = name
            with name_label:
                name_tip = ui.tooltip(name).props("no-parent-event").style(
                    "max-width:min(44rem,90vw);overflow-wrap:anywhere;font-size:13px;line-height:1.5")
            row.on("focus", js_handler=f"""event => {{
                const label = getHtmlElement({name_label.id});
                if (event.currentTarget.matches(':focus-visible') && label.scrollWidth > label.clientWidth)
                    runMethod({name_tip.id}, 'show', []);
            }}""")
            row.on("blur", js_handler=f"() => runMethod({name_tip.id}, 'hide', [])")
            row.on("keydown.escape", js_handler=f"() => runMethod({name_tip.id}, 'hide', [])")
            id_label = ui.label(uid).classes("pv-ud-c-id")
            id_label.props["title"] = uid
            count = ui.label(self._count_text(uid)).classes("pv-ud-c-count").props("data-testid=unified-row-count")
            last_text = U.format_last_downloaded(local_stamp(author.get("last_downloaded")))
            last_label = ui.label(last_text).classes("pv-ud-c-last").props(
                "data-testid=unified-row-last")
            last_label.props["title"] = last_text
        row.on("click", lambda _e, u=uid: self.toggle_pick(u))
        for key in ("space", "enter"):
            row.on(f"keydown.{key}.prevent.stop", lambda _e, u=uid: self.toggle_pick(u))
        self._rows[uid] = dict(row=row, icon=icon, star=star, star_icon=star_icon, author=author, count=count)

    def _update_row(self, uid):
        entry = self._rows.get(uid)
        author = U.find_author(self.authors, uid)
        if entry is None or author is None:
            return
        on = bool(author.get("is_favorite"))
        entry["star"].props["data-on"] = "true" if on else "false"
        entry["star"].props["aria-pressed"] = "true" if on else "false"
        entry["star"].update()
        entry["star_icon"].props["name"] = "star" if on else "star_border"
        entry["star_icon"].update()

    def _sync_marks(self):
        """チェック印だけを合わせる（表は作り直さない）。"""
        chosen = set(self.target_ids())
        for uid, entry in self._rows.items():
            picked = uid in chosen
            flag = "true" if picked else "false"
            if entry["row"].props["data-picked"] == flag:
                continue
            entry["row"].props["data-picked"] = flag
            entry["row"].props["aria-checked"] = flag
            entry["row"].update()
            entry["icon"].set_visibility(picked)
        self._sync_header_check()

    def _sync_header_check(self):
        state = self.header_check_state()
        aria = "mixed" if state == "partial" else "true" if state == "all" else "false"
        if (self.header_check.props.get("data-state") != state
                or self.header_check.props.get("aria-checked") != aria):
            self.header_check.props["data-state"] = state
            self.header_check.props["aria-checked"] = aria
            self.header_check.update()
        icon_name = "remove" if state == "partial" else "check"
        if self.header_check_icon.props.get("name") != icon_name:
            self.header_check_icon.props["name"] = icon_name
            self.header_check_icon.update()
        self.header_check_icon.set_visibility(state in ("all", "partial"))

    def _current_targets_render_key(self):
        if self.mode != "followed":
            return (self.mode, (), 0)
        return (
            self.mode,
            tuple((str(t["user_id"]), str(t.get("name") or ""), t.get("origin")) for t in self.targets[:400]),
            len(self.targets),
        )

    def render_targets(self):
        """この回の対象チップを全部作り直す（まとめて増減したとき・モードを替えたとき）。"""
        if self.closed:
            return
        render_key = self._current_targets_render_key()
        expected_chips = len(render_key[1])
        if (getattr(self, "_targets_render_key", None) == render_key
                and len(self._chips) == expected_chips):
            self.refresh_chip_status()
            self._sync_target_header()
            return
        if self.chip_list.default_slot.children:
            self.chip_list.clear()
        self._chips = {}
        self._chip_overflow = self.mode == "followed" and len(self.targets) > 400
        if self.mode == "followed":
            with self.chip_list:
                for target in self.targets[:400]:
                    self._chip(target)
                remaining = len(self.targets) - len(self._chips)
                if remaining:
                    ui.label(f"ほか {remaining} 人").classes("pv-ud-sub").props("data-testid=unified-chip-overflow")
        self._targets_render_key = render_key
        self._sync_target_header()

    def _chip_status(self, uid):
        if uid in self.progress.failed_authors:
            return ("failed", "作者が見つかりません（退会またはIDの誤りの可能性）"
                    if self.progress.author_errors.get(uid) == 'author_not_found'
                    else "取得失敗（通信・認証などを確認）")
        kind, index, total = self.progress.chip(uid)
        text = "完了" if kind == "done" else f"取得中 {index}/{total}" if kind == "in_progress" else "待機"
        return kind, text

    def _chip(self, target):
        uid = str(target["user_id"])
        kind, text = self._chip_status(uid)
        row = ui.element("div").classes("pv-ud-chip")
        row.props.update({"data-testid": "unified-chip", "data-user-id": uid,
                          "data-origin": target["origin"], "data-status": kind})
        with row:
            # Both strings are static for this chip; render them together instead of
            # creating two reactive server elements per visible target.
            name = escape(str(target.get("name") or uid))
            ui.html(f'<div class="nm" title="{name}">{name}</div><div class="id">{escape(uid)}</div>',
                    sanitize=False).classes("who")
            status = ui.label(text).classes("st").props(f"data-kind={kind}")
            drop = ui.html('<i class="q-icon notranslate material-icons" aria-hidden="true">close</i>',
                           tag="button", sanitize=False).classes("x pv-focus-ring").props(
                "type=button data-testid=unified-chip-remove title=取り消す aria-label=取り消す")
            # Move focus before the server removes the focused button from the DOM.
            drop.on("click", lambda _e, u=uid: self.drop_target(u), js_handler=f"""e => {{
                if (e.currentTarget === document.activeElement && !e.currentTarget.closest('.pv-ud-running'))
                    document.getElementById('{self.panel_close.html_id}')?.focus();
                emit();
            }}""")
        self._chips[uid] = dict(row=row, status=status)

    def _sync_target_header(self):
        followed = self.mode == "followed"
        self.chip_list.set_visibility(followed)
        self.bookmark_chip.set_visibility(not followed)
        self.targets_empty.set_visibility(followed and not self.targets)
        count = f"{len(self.targets)} 人" if followed else "全体"
        self.target_count.set_text(count)
        self.panel_label.set_text(f"対象 {count}・実行")

    def refresh_chip_status(self, user_ids=None):
        """チップの状態（待機/取得中/完了/失敗）だけを書き換える。チップは作り直さない。"""
        ids = self._chips if user_ids is None else user_ids
        for uid in ids:
            entry = self._chips.get(str(uid))
            if entry is None:
                continue
            kind, text = self._chip_status(uid)
            if entry["status"].text != text:
                entry["status"].set_text(text)
            if entry["status"].props.get("data-kind") != kind:
                entry["status"].props["data-kind"] = kind
                entry["status"].update()
                entry["row"].props["data-status"] = kind
                entry["row"].update()

    def _render_favorite_card(self):
        count = sum(1 for a in self.authors if a.get("is_favorite"))
        self.favorite_count.set_text("—" if self._author_loading else f"{count} 人")

    def render_controls(self):
        if self.closed:
            return
        visibility = tuple(v for v, on in (('show', self.bm_show), ('hide', self.bm_hide)) if on)
        self.estimate.update(EstimateSelection(visibility=visibility) if self.mode == 'bookmark' else
                             EstimateSelection(authors=tuple(self.target_ids()), target_type=self.target_type))
        if self.running:
            self.root.classes(add="pv-ud-running")
        else:
            self.root.classes(remove="pv-ud-running")
        for button in self.mode_buttons.values():
            self._set_disabled(button, self.running)
        reason = self.run_block_reason()
        runnable = not reason
        self._set_disabled(self.run_button, not runnable)
        title = reason or ""
        self.run_wrap.props["title"] = title
        self.run_wrap.update()
        self.run_button.props["aria-label"] = reason if reason else "実行"
        self.run_button.update()
        self.run_label.set_text("実行中" if self.running else "実行")
        for button in (self.details_button, self.bm_unfollowed_button, self.bookmark_open_button):
            self._set_disabled(button, self._starting())
        self.settings_button.set_visibility(
            not self._starting() and self.on_open_preferences is not None and self.engine is None)
        idle = not self.running
        paused = self.run_state == "paused"
        self._set_disabled(self.pause_button, idle or self.engine is None or self.run_state == "stopping")
        self._set_disabled(self.stop_button, idle or self.engine is None or self.run_state == "stopping")
        self._set_disabled(self.type_button, not idle)
        self.pause_icon.props["name"] = "play_arrow" if paused else "pause"
        self.pause_icon.update()
        pause_action = "再開" if paused else "一時停止"
        self.pause_button.props.update({"title": pause_action, "aria-label": pause_action})
        self.pause_button.update()
        self.type_icon.props["name"] = TYPE_ICONS[self.target_type]
        self.type_icon.update()
        # Show the candidates allowed by the selected route and the bookmark classifier.
        native = bool(getattr(getattr(self.services, "managed_downloads", None), "author_storage", None)
                      or getattr(self.services, "author_media", None))
        kinds = []
        if self.target_type != "novel":
            kinds.extend(("イラスト", "漫画"))
            if native:
                kinds.append("うごイラ")
        wants_novels = native and self.target_type != "illust"
        novels_held = wants_novels and getattr(self.services, "_novel_writer_unavailable", False)
        if wants_novels and not novels_held:
            kinds.append("小説")
        hold_note = "（小説の保存は保留）" if novels_held else ""
        self.bm_scope.set_text("対象：" + ("・".join(kinds) or "なし") + hold_note)
        type_label = TYPE_TOOLTIPS[self.target_type]
        self.type_button.props.update({
            "title": type_label,
            "aria-label": f"取得する作品種別を切り替える（現在：{type_label}）",
        })
        self.type_button.update()
        for button in (self.select_all_button, self.deselect_all_button, self.favorite_add_button):
            self._set_disabled(button, self.running)

    def _save_label(self):
        getter = getattr(self.services, "managed_save_label", None)
        return getter() if callable(getter) else "専用管理フォルダー"

    # ---- the band: open / close, the record boxes ---------------------------------------------
    def on_body_size(self, height):
        """Use the visible space for the columns when deciding whether to close the band."""
        try:
            height = float(height)
        except (TypeError, ValueError):
            return
        if height <= 0:
            return
        self.body_h = height
        if self.band_open and height < BODY_MIN_H:
            self._set_band_open(False)

    def toggle_band(self):
        if self.closed:
            return False
        if not self.band_open:
            # 開くと本体が 56px 縮む。それで BODY_MIN_H を割るなら開かない（元 T-0190）。
            if self.body_h and self.body_h - SUMMARY_BAND_H < BODY_MIN_H:
                self.set_notice("ウィンドウの高さが足りないため詳細を開けません。縦に広げて再度お試しください。")
                return False
            self.notice_text = ""
        self._set_band_open(not self.band_open)
        return True

    def _set_band_open(self, value):
        old_height = self.band_height
        self.band_open = bool(value)
        self.band_height = BAND_OPEN_H if self.band_open else BAND_CLOSED_H
        if self.body_h:
            self.body_h += old_height - self.band_height
        self.band.props["data-open"] = "true" if self.band_open else "false"
        self.hint_row.props["aria-expanded"] = "true" if self.band_open else "false"
        self.hint_row.update()
        self.band.style(replace=f"height:{self.band_height}px;flex-basis:{self.band_height}px")
        self.sumband.set_visibility(self.band_open)
        self.hint_caret.props["name"] = "keyboard_arrow_down" if self.band_open else "keyboard_arrow_up"
        self.hint_caret.update()
        self.hint_text.set_text("クリックで詳細を閉じる" if self.band_open else "クリックで詳細を開く")
        self.render_band_boxes()
        self._render_band()

    def render_band_boxes(self):
        """「この回の記録」: 開始・進捗・完了見込・経過（元 _apply_detail）。閉じている間は作らない。"""
        if not self.band_open or self.closed:
            return
        progress = self.progress
        start = self.run_started
        if start is not None:
            end = self.run_ended or datetime.now()
            elapsed_sec = max(0.0, (end - start).total_seconds())
        else:
            elapsed_sec = 0.0
        elapsed_text, eta_text = U.estimate_completion(start, progress.done, progress.total, elapsed_sec,
                                                       work_idx=progress.work_idx, work_total=progress.work_total)
        failed = int((progress.counts or {}).get("n_failed", 0)) + len(progress.failed_authors)
        if progress.kind == "bookmarks":
            now_value = f"{progress.done}/{progress.total}件の一覧"
            if self.band_state in ("running", "paused", "stopping") and progress.total:
                now_value = self._bookmark_text() or now_value
        elif progress.done <= 0 and progress.work_total > 0:
            now_value = f"作品 {progress.work_idx}/{progress.work_total}"
            if progress.work_title:
                now_value += f": {progress.work_title}"
        else:
            now_value = f"{progress.done}/{progress.total}人"
        if failed > 0:
            now_value += f" ・失敗{failed}"
        if start is None:
            start_text = "—"
            eta_display = "—"
            elapsed_display = "—"
        else:
            start_text = U.format_hms(start)
            eta_display = eta_text or ("算出中…" if self.band_state in ("running", "paused", "stopping") else "—")
            elapsed_display = elapsed_text
        self.box_values["start"].set_text(start_text)
        self.box_values["start"].props["title"] = start_text
        self.box_values["now"].set_text(now_value)
        self.box_values["now"].props["title"] = now_value
        self.box_values["now"].props["data-danger"] = "true" if failed > 0 else "false"
        self.box_values["now"].update()
        self.box_values["eta"].set_text(eta_display)
        self.box_values["eta"].props["title"] = eta_display
        self.box_values["elapsed"].set_text(elapsed_display)
        self.box_values["elapsed"].props["title"] = elapsed_display

    def _bookmark_text(self):
        """元の「公開ブックマーク: c / t 件」。"""
        from ..bookmark_run import ROW_VISIBILITY, VISIBILITY_LABELS
        progress = self.progress
        name = ROW_VISIBILITY.get(str(progress.current))
        if name is None or not progress.work_total:
            return ""
        return f"{VISIBILITY_LABELS[name]}: {max(0, min(progress.work_idx - 1, progress.work_total))} / {progress.work_total} 件"

    def _render_band(self):
        if self.closed:
            return
        progress = self.progress
        if self.band_state in ("idle",):
            text = U.status_text("idle")
        else:
            index = min(progress.done + (1 if progress.current else 0), progress.total) if progress.total else 0
            text = U.status_text(self.band_state, pause_reason=progress.pause_reason,
                                 index=index, total=progress.total, outcome_code=self.band_error)
            if self.band_state == 'done' and progress.failed_authors:
                text = f'取得できなかった作者が {len(progress.failed_authors)} 人います。'
            if progress.kind == "bookmarks" and self.band_state == "running":
                text = self._bookmark_text() or text
            elif self.band_state == "running" and progress.current and progress.total:
                if self._band_author is None or self._band_author[0] != progress.current:
                    author = U.find_author(self.authors, progress.current)
                    self._band_author = progress.current, (author or {}).get("name") or progress.current
                name = self._band_author[1]
                text = f"{index} / {progress.total} 人目 {name} を処理しています…"
                if progress.work_title and progress.work_total > 0:
                    position = progress.work_position or min(max(1, progress.work_idx), progress.work_total)
                    text += f"（作品 {position}/{progress.work_total}: {progress.work_title}）"
        interrupted = self.resumable is not None and not self.running
        if interrupted and self.band_state == "idle":
            code = getattr(self.resumable, "error_code", "")
            text = U.status_text("interrupted", outcome_code=code) or U.INTERRUPTED_TEXT
        account_unknown = False
        if interrupted and getattr(self.resumable, "kind", "") == "bookmarks":
            try:
                account_unknown = not (self.resumable.account_id and
                    self.engine.ledger.has_verified_bookmark_account(self.resumable.run_id))
            except Exception:
                account_unknown = True
            if account_unknown:
                text = "要確認（アカウント不明）。破棄して新規実行してください。"
        self.band_status.set_text(text)
        self.band_status.props["title"] = text
        self.resume_button.set_visibility(interrupted and not account_unknown)
        self.discard_button.set_visibility(interrupted)
        if self.mode == "bookmark" or progress.kind == "bookmarks" and self.running:
            summary = (f"ブックマークDL · {'階層化' if self.bm_hierarchical else 'フラット'} · "
                       f"保存先 {self._save_label()}")
        else:
            summary = f"差分DL · {TYPE_LABELS[self.target_type]} · 保存先 {self._save_label()}"
        if self.band_state in ("done", "stopped", "failed") and progress.failed_authors:
            summary = f"取得に失敗した作者 {len(progress.failed_authors)} 人 · " + summary
        if self.notice_text:
            summary = self.notice_text
        self.band_summary.set_text(summary)
        if isinstance(getattr(self.band_summary, "props", None), dict):
            self.band_summary.props["title"] = summary
            self.band_summary.update()
        mode, width = "hidden", 0
        if self.band_state in ("running", "paused", "stopping") and progress.total:
            if progress.done <= 0:
                mode = "indeterminate"
            else:
                mode, width = "determinate", min(100, progress.done * 100 // progress.total)
        elif self.band_state == "done":
            mode, width = "determinate", 100
        self.bar.props["data-mode"] = mode
        self.bar.props["data-paused"] = str(self.band_state == "paused").lower()
        self.bar.update()
        self.bar_fill.style(replace=f"width:{width}%")
        self.bar.set_visibility(mode != "hidden")
        self.render_band_boxes()

    # ------------------------------------------------------------------ shell contract
    def set_active(self, active):
        if self.closed:
            return
        active = bool(active)
        if active != self.active:
            self.epoch += 1
            self._counts_failed_revision = None
        self.active = active
        self.root.props["data-active"] = str(active).lower()
        self.root.update()
        if not active and self.unfollowed_view is not None:
            self.unfollowed_view.hide()
        if not active and self._discard_dialog is not None:
            self._discard_dialog.close()
        if not active and self.legacy_open:
            self.dialog.close()            # 他のタブへ移るとき、詳細ダイアログを開いたままにしない
            self.legacy_open = False
        self._set_legacy_active()
        if active:
            self.refresh_bookmark_layout()
            self.sync_engine()
            self.refresh_resumable()
            self.render_targets()
            self.render_controls()
            if self._loaded:
                self._schedule_reload()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.active = False
        self.estimate.close()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._unsubscribe_following is not None:
            self._unsubscribe_following()
            self._unsubscribe_following = None
        if self.unfollowed_view is not None:
            self.unfollowed_view.close()
        if self.legacy is not None:
            self.legacy.close()
