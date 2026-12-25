"""メタデータ後埋めの自動実行ループ（元 scheduler.py:104-123 相当）。

このモジュールはスレッドとタイミングだけを持つ。通信・台帳・停止ゲートは
呼び出し側の ``run_pass`` が責任を持つ（metadata_runner.py の「スレッドを持たない」
契約はそのまま保つ）。通信の暴走を防ぐため、

* 設定が OFF のあいだは ``run_pass`` を一度も呼ばない。
* 最初の周は起動後 600 秒以降、以降も最短 600 秒。設定変更では前倒ししない。
* 1 周の件数上限・停止ゲート・ダウンロード優先は ``run_pass`` 側で守る。
* 認証や全体障害で止まったら 15 分から倍々（最大 6 時間）で間隔を空ける。
* 停止要求には待ち時間を即座に切り上げて応じる。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from time import monotonic
from typing import Callable

from .managed_network_stop_gate import ManagedNetworkStopped
from . import home_verification
from .metadata_runner import MetadataRunSummary
from .pixiv_read_client import HTTPStatusRejected
from .request_policy import observe_metadata_auto_rate_stop, request_checkpoint

MIN_AUTO_SPACING_SECONDS = 600.0
AUTO_ATTEMPT_LIMIT = 50
# Verified identity is reused (0 requests), or checks the home page and account
# statistics (2). Reserve both even when proof is reused. Each digest-pinned
# artwork detail consumes at most one attempt under the no-retry scope.
AUTO_DETAIL_LIMIT = AUTO_ATTEMPT_LIMIT - 2

DEFAULT_INTERVALS = {
    'idle': 1800.0,          # 対象が無い、または一巡して残りが無い
    'after_work': 600.0,     # 件数上限で打ち切った。続きを少し空けて見る
    'busy': 600.0,           # ダウンロード中など。急がない
    'stopped': 600.0,        # 取得停止ゲートが閉じている
    'backoff_start': 900.0,  # 認証・全体障害の最初の待ち
    'backoff_max': 21600.0,
}
_BACKOFF_REASONS = frozenset((
    'global_failure', 'authentication_unverified', 'authentication_or_state_unavailable',
    'five_consecutive_unknown_failures', 'managed_state_changed',
))


def next_delay(summary: MetadataRunSummary, backoff: float,
               intervals: dict | None = None) -> tuple[float, float]:
    """(次の周までの秒数, 新しい backoff)。失敗の連続は倍々、成功で 0 に戻す。"""
    iv = {**DEFAULT_INTERVALS, **(intervals or {})}
    reason = summary.stopped
    if reason in _BACKOFF_REASONS:
        backoff = iv['backoff_start'] if not backoff else min(backoff * 2, iv['backoff_max'])
        return backoff, backoff
    if reason == 'download_busy':
        return iv['busy'], backoff
    if reason == 'network_stopped':
        return iv['stopped'], backoff
    if reason:
        return iv['busy'], backoff
    return (iv['after_work'] if summary.target > 0 else iv['idle']), 0


@dataclass(frozen=True, slots=True)
class MetadataStatus:
    """「メタデータ: N / M 件（残り R …）」の素。数は保存済み作品の件数（元 count_meta_status）。"""
    filled: int = 0
    total: int = 0
    remaining: int = 0
    gave_up: int = 0
    blocked: int = 0

    @property
    def text(self) -> str:
        # 「残り」を必ず出す。終わったのか止まったのかが画面から分かるように（元と同じ）。
        tail = f' ／ 3回試しても取れなかった {self.gave_up}' if self.gave_up else ''
        if self.blocked:
            tail += f' ／ 通信できず保留 {self.blocked}'
        return f'メタデータ: {self.filled} / {self.total} 件（残り {self.remaining}{tail}）'


class FencedTransport:
    """1 回の GET ごとに新規ダウンロード受付の鍵を取る（一巡のあいだ握り続けない）。"""

    def __init__(self, inner, lock):
        self._inner = inner
        self._lock = lock

    def _call(self, operation, *args):
        with self._lock:
            request_checkpoint()
            try:
                return operation(*args)
            except (HTTPStatusRejected, ManagedNetworkStopped) as error:
                # The real transport observes this too. Keep the contract for
                # injected transports and already-committed 429 STOP.
                observe_metadata_auto_rate_stop(error.status_code)
                raise

    def verify_identity(self):
        return self._call(self._inner.verify_identity)

    def fetch_detail(self, work_id, expected_author_id):
        return self._call(self._inner.fetch_detail, work_id, expected_author_id)


class MetadataAutoRunner:
    """デーモンスレッド 1 本。start() は何度呼んでも 2 本目を立てない。"""

    def __init__(self, run_pass: Callable[[], MetadataRunSummary],
                 enabled: Callable[[], bool], *, initial_delay: float = MIN_AUTO_SPACING_SECONDS,
                 intervals: dict | None = None, clock: Callable[[], float] = monotonic,
                 halted: Callable[[], bool] = lambda: False):
        if not all(callable(value) for value in (run_pass, enabled, clock, halted)):
            raise TypeError('callables required')
        self._run_pass = run_pass
        self._enabled = enabled
        self._initial = max(MIN_AUTO_SPACING_SECONDS, float(initial_delay))
        self._intervals = intervals
        self._clock = clock
        self._halted = halted
        self._lock = Lock()
        self._thread: Thread | None = None
        self._stop = Event()
        self._wake = Event()
        self._backoff = 0.0
        self.next_run_display = None

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive() and not self._stop.is_set()

    def start(self) -> None:
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError('metadata auto runner already stopped')
            if self._thread is not None:
                return
            self._thread = Thread(target=self._loop, name='pixivvault-metadata-auto', daemon=True)
            self._thread.start()

    def wake(self) -> None:
        """設定の変更を待たずに、次の判断をすぐやり直させる。"""
        self._wake.set()

    def stop(self, timeout: float = 150.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            if thread.is_alive():
                raise TimeoutError('metadata auto runner shutdown not confirmed')

    def _wait(self, seconds: float) -> None:
        # Recheck the monotonic deadline and a cross-route 429 periodically.
        # Settings changes or other wakes never change a reserved deadline.
        self._wake.wait(min(seconds, 60.0))
        self._wake.clear()

    def _loop(self) -> None:
        due = self._clock() + self._initial
        try:
            while not self._stop.is_set() and not self._halted():
                remaining = due - self._clock()
                try:
                    if home_verification.pending() or not self._enabled():
                        self.next_run_display = None
                        self._wait(remaining if remaining > 0 else 60.0)
                        continue
                    if remaining > 0:
                        self.next_run_display = (datetime.now() + timedelta(seconds=remaining)).isoformat(
                            timespec='minutes', sep=' ')
                        self._wait(remaining)
                        continue
                    self.next_run_display = None
                    summary = self._run_pass()
                except Exception:
                    summary = MetadataRunSummary(stopped='global_failure')
                delay, self._backoff = next_delay(summary, self._backoff, self._intervals)
                # No catch-up. Space runs from completion, even after failure or
                # interruption. Wall time is for display only.
                due = self._clock() + max(MIN_AUTO_SPACING_SECONDS, delay)
        finally:
            self.next_run_display = None


__all__ = ['MetadataAutoRunner', 'MetadataStatus', 'FencedTransport', 'next_delay',
           'DEFAULT_INTERVALS']
