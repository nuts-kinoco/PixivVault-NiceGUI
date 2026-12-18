"""同一clientの閲覧画面で使う、原版順のカードサイズ操作。"""

from nicegui import ui

from .grid_layout import MAX_COLUMNS


def size_buttons(on_change, *, prefix: str, small_first: bool = False) -> dict[str, ui.button]:
    result = {}
    sizes = (("大", "large", "crop_square"),
             ("中", "medium", "grid_view"),
             ("小", "small", "grid_3x3"))
    for label, size, icon in reversed(sizes) if small_first else sizes:
        button = ui.button(label, icon=icon, color=None,
                           on_click=lambda _, value=size: on_change(value))
        button.props(f"flat dense stack no-caps aria-pressed=false data-testid={prefix}-size-{size}")
        button.props['aria-label'] = f"サムネイル{label}" if prefix == 'duplicate' else f"カードサイズ {label}"
        button.classes("pv-card-size pv-size-button")
        result[size] = button
    return result


def labeled_size_buttons(on_change, *, prefix: str) -> dict[str, ui.button]:
    with ui.row().classes('pv-library-sizes items-center no-wrap').props('role=group') as group:
        heading = ui.label('カードサイズ').classes('pv-subtitle')
        group.props['aria-labelledby'] = heading.html_id
        return size_buttons(on_change, prefix=prefix)


def update_size_buttons(buttons: dict, size: str) -> None:
    if size not in MAX_COLUMNS:
        raise ValueError("invalid card size")
    for value, button in buttons.items():
        selected = value == size
        button.classes(add="pv-size-selected" if selected else "pv-size-button",
                       remove="pv-size-button" if selected else "pv-size-selected")
        button.props(f"aria-pressed={'true' if selected else 'false'}")
