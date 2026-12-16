"""Shared loading and failure presentation for thumbnails."""
from nicegui import ui


_LOADING_SKELETON = (
    '<span class="pv-image-skeleton{extra}" role="status" aria-live="off" aria-busy="true">'
    '<span class="pv-image-ring" aria-hidden="true"></span>'
    '<span class="pv-image-skeleton-label">読込中</span>'
    '</span>'
)


def loading_image(source='', *, awaiting_source=False):
    image = ui.image(source)
    image.props['loading-show-delay'] = 150
    image.add_slot('loading', _LOADING_SKELETON.format(extra=''))
    if awaiting_source:
        image.add_slot('default', _LOADING_SKELETON.format(extra=' pv-image-waiting'))
        image.classes('pv-image-awaiting')
    return image


def image_failure_slot(image):
    with image.add_slot('error'):
        with ui.column().classes('absolute-full flex-center q-pa-sm').props(
                'role=status data-testid=thumbnail-unavailable'):
            ui.icon('broken_image').style('font-size:32px')
            ui.label('画像を取得できませんでした').classes('text-caption text-center')
            ui.tooltip('通信の混雑や取得失敗で画像を表示できません。処理が終わってから画面を再表示してください。')
    return image
