# ダウンロード作者一覧 A17（2027-01-01）

- 起点は隔離版 0d0334609abd52e3103d42aa0e05c0b3304b96b1。本人指示 OWNER-A17-20270101-0216 により通常閉と明示展開中の一時面積例外、J3／UI-03 の高さ保護、125%の三重警告のみ旧比較なしを採用。仕様と例外台帳に反映した。
- 準備済みの隔離候補で、ダウンロード表示中の上下余白と停止通知の折り返しだけを修正した。合成4人の実UI部品で通常と三重警告、明暗、固定4寸法・125%相当・実ページズーム200%の24条件を確認。1280×800の閉は通常57.983%、三重55.054%。固定640×400と200%三重で先頭完全1行。125%通常42.013%は下限4.072%以上、三重33.520%は単独評価。
- 検証は隔離先の repo から既設Pythonで python -B ../verify_tests.py pytest-final、python -B ../measure.py finalnormal normal fixed zoom 125 wide small large、python -B ../measure.py finalwide stress wide small 125 large、python -B ../measure.py finalnarrow stress fixed zoom、python -B ../audit.py。再現時は出力先名を新しくする。測定対象の横溢れ・重なり0件。関連pytestは49件合格、起点でも失敗する旧42px固定の1件は未解決。34pxの採択済み寸法と旧テストの扱いを独立審査に提示。
- 最終SHA、全原票、再現条件と戻し方は S:/Work/PV/owner-a17-final-20270101/RESULT.md に記録。Neonの独立採否、実機OS倍率、Native・正式版・全体受入は未確認。
