from pathlib import Path

from pixivvault_nicegui.ui import theme


def test_outlined_focus_uses_one_outer_ring():
    root = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui' / 'ui'
    for path in root.rglob('*.py'):
        assert 'input-class=pv-focus-ring' not in path.read_text(encoding='utf-8')
    preferences = (root / 'preferences_view.py').read_text(encoding='utf-8')
    migration = (root / 'stop_migration_view.py').read_text(encoding='utf-8')
    assert preferences.count("classes('w-full pv-management-input')") >= 3
    assert "classes('pv-management-input').props('data-testid=migration-path')" in migration
    source = Path(theme.__file__).read_text(encoding='utf-8')
    assert '.pv-management-input:has(input:focus-visible) .q-field__control::after { border-color:transparent; }' in source
    assert 'outline:var(--pv-focus-ring-outline); outline-offset:0; box-shadow:none;' in source
