"""Asynchronous local estimate beside the existing download controls."""

import asyncio
from nicegui import ui

from ..download_estimate import DownloadEstimator, EstimateSelection, EstimateSources

EMPTY = '対象を選ぶと見積りが表示されます'
LOADING = '見積りを更新中…'
UNAVAILABLE = '一部を見積もれません。取得を開始するまで確定しません'


class DownloadEstimatePanel:
    def __init__(self, services):
        self.estimator = getattr(services, 'download_estimator', None) or DownloadEstimator()
        self.sources = getattr(services, 'download_estimate_sources', EstimateSources)
        self._selection = EstimateSelection()
        self._key = None
        self._pending = None
        self._task = None
        self._closed = False
        with ui.column().classes('pv-ud-card w-full gap-1 break-words').props(
                'data-testid=download-estimate') as self.root:
            ui.label('実行前の見積り（通信なし）').classes('pv-dialog-title')
            with ui.column().classes('w-full gap-0').props('role=status aria-atomic=true'):
                self.status = ui.label(EMPTY)
                self.rows = [ui.label().classes('w-full pv-subtitle') for _ in range(5)]
            ui.label('手元の記録からの目安です。Pixiv 上の新作・削除・ページ数は実行時に確定します').classes('pv-subtitle')
        self._clear_rows()

    def update(self, selection=None):
        if self._closed:
            return
        if selection is not None:
            self._selection = selection
        selection = self._selection
        if not selection:
            self._key = self._pending = None
            self.status.set_text(EMPTY)
            self._clear_rows()
            return
        try:
            sources = self.sources()
        except (OSError, ValueError, RuntimeError):
            self._key = self._pending = None
            self.status.set_text(UNAVAILABLE)
            self._clear_rows()
            return
        key = selection, sources.generation
        if key == self._key:
            return
        self._key = key
        self._pending = key, selection, sources
        self.status.set_text(LOADING)
        self._clear_rows()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain(), name='download estimate')

    async def _drain(self):
        while self._pending is not None and not self._closed:
            key, selection, sources = self._pending
            self._pending = None
            try:
                result = await asyncio.to_thread(self.estimator.calculate, selection, sources)
                current = self.sources()
            except (OSError, ValueError, RuntimeError):
                if not self._closed and key == self._key:
                    self.status.set_text(UNAVAILABLE)
                continue
            if self._closed or key != self._key:
                continue
            if current.generation != sources.generation:
                self.update()
            else:
                self._display(result)

    def _clear_rows(self):
        for row in self.rows:
            row.set_visibility(False)

    def _display(self, result):
        if result.complete_selection:
            target = f'{result.known} 件'
            new = f'約 {result.new} 件（確認中 {result.unknown} 件を含めると最大 {result.new + result.unknown} 件）'
        else:
            target = ('作品件数未定' if not result.known else
                      f'既知 {result.known} 件＋未取得範囲')
            new = f'既知の未保存 {result.new} 件＋未取得範囲は実行時に確定'
        if result.authors:
            target = f'{result.authors} 人／{target}'
        requests = '未定'
        if result.list_requests is not None:
            requests = f'一覧取得だけで {result.list_requests} 回以上'
        duration = '未定' if result.minimum_wait is None else f'最低待機目安 {result.minimum_wait:.1f} 秒'
        verified = f'{result.verified} 件' if result.known or result.complete_selection else '件数未定'
        unknown = f'{result.unknown} 件' if result.complete_selection else f'既知 {result.unknown} 件＋未取得範囲'
        self.status.set_text('')
        for row, text in zip(self.rows, (
                f'選択した作者／作品 {target}',
                f'保存確認済み {verified}',
                f'保存状態未確認 {unknown}',
                f'新規の目安 {new}',
                f'通信回数／所要時間 {requests}／{duration}（転送・停止・再試行を含まず）',
        )):
            row.set_text(text)
            row.set_visibility(True)

    def close(self):
        self._closed = True
        self._pending = None
