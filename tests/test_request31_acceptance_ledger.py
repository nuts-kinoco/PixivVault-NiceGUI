"""Keep the corrected screen evidence and the two status snapshots aligned."""
import json
from pathlib import Path
import re


def test_request31_acceptance_ledger_uses_a_pair_for_each_theme():
    docs = Path(__file__).resolve().parents[1] / 'docs'
    ledger = (docs / 'FEATURE_LEDGER_2026-11-17.md').read_text(encoding='utf-8')
    rows = {
        fields[1].strip(): [part.strip() for part in fields[2:5]]
        for line in ledger.splitlines() if line.startswith(('| F-', '| U-'))
        if (fields := line.split('|'))
    }
    for theme in ('dark', 'light'):
        result, _, sources = rows[f'U-S06_1920x1080_{theme}_loading']
        assert result == '不合格'
        for edition in ('native', 'flet'):
            assert f'compare-1920-{theme}-{edition}-ranking-loading-after-zero.jpg' in sources
    for condition, (_, _, sources) in rows.items():
        if re.search(r'_(dark|light)_', condition):
            theme = condition.split('_')[2]
            assert all(f'-{theme}-' in file for file in sources.split(', ')
                       if file.startswith('compare-'))


def test_request31_acceptance_counts_retract_unproven_feature_pass():
    docs = Path(__file__).resolve().parents[1] / 'docs'
    ledger = (docs / 'FEATURE_LEDGER_2026-11-17.md').read_text(encoding='utf-8')
    for row in ('F-DL-02', 'F-FA-01', 'U-S09_1920x1080_dark_normal'):
        assert f'| {row} | 未確認 |' in ledger
    snapshots = [
        json.loads((docs / file).read_text(encoding='utf-8'))['native_acceptance_9d6da5e']
        for file in ('progress_manual.json', 'status.json')
    ]
    assert snapshots[0] == snapshots[1]
    assert snapshots[0]['feature_acceptance'] == {
        'total': 57, 'passed': 2, 'not_passed': 3, 'unverified': 51, 'out_of_scope': 1,
    }
    assert snapshots[0]['screen_acceptance'] == {
        'total': 233, 'passed': 54, 'not_passed': 9, 'unverified': 170,
    }
    for field in ('feature_acceptance', 'screen_acceptance'):
        totals = snapshots[0][field]
        assert totals['total'] == sum(value for key, value in totals.items() if key != 'total')
