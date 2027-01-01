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
            ui.label('実行前の見積り').classes('pv-dialog-title')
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
        else:
            target = ('作品件数未定' if not result.known else
                      f'既知 {result.known} 件・未取得範囲あり')
        if result.authors:
            target = f'{result.authors} 人・{target}'
        new = (f'約 {result.new} 件・不明（実行時に確定）' if result.pages_incomplete and not result.new_pages else f'約 {result.new} 件・約 {result.new_pages} 枚')
        if result.pages_incomplete and result.new_pages:
            new += '（残りは実行時に確定）'
        if result.pages_incomplete and not result.new and not result.new_pages:
            new = '不明（実行時に確定）'  # nothing is known yet; do not show it as zero
        size = '不明（実行時に確定）' if result.pages_incomplete and not result.new_pages else '不明'
        if result.estimated_bytes is not None:
            value = result.estimated_bytes
            unit = 'GB' if value >= 1024 ** 3 else 'MB'
            size = f'約 {value / (1024 ** 3 if unit == "GB" else 1024 ** 2):.1f} {unit}'
            if result.pages_incomplete:
                size += '（残りは実行時に確定）'
        verified = f'{result.verified} 件' if result.known or result.complete_selection else '件数未定'
        unknown = f'{result.unknown} 件' if result.complete_selection else f'既知 {result.unknown} 件・未取得範囲あり'
        self.status.set_text('')
        for row, text in zip(self.rows, (
                f'選択した作者／作品 {target}',
                f'保存確認済み {verified}',
                f'保存状態未確認 {unknown}',
                f'新規の目安 {new}',
                f'必要な容量の目安 {size}',
        )):
            row.set_text(text)
            row.set_visibility(True)

    def close(self):
        self._closed = True
        self._pending = None
