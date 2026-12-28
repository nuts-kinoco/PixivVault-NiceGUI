# 元版の作者フォルダー・GIFとライブラリ初回表示

対象は `fix/library-folder-20261228`。製品の比較元は `12107e712b0e0e3a64b325a6782fcb4c752a5782`（起点 `a86fc15b` に失敗試験と記録を追加）。元版は `3ac3aa0d47a64785251593bcb09bb2d5f6df374b` を読取りのみで確認した。

## 原因と元版の根拠

- 元版の `library_tab.py:199` は `database.py:903–918` の `get_library_works()` で未削除の作品行を取得する。この段階で画像を開いて検証する処理はない。`library_tab.py:1514` の作者別索引、`style_infer.py:191` の `StoreIndex` も、名前の索引作成と画像本体の読取りを分けている。
- 元版の `tools/scan_style_embeddings.py:152–234,260` は親を最大2階層たどり、作者フォルダーとZIPを列挙する。フォルダー内は再帰的にファイル名を調べ、開けないZIPは飛ばし、同じページ番号は保存先の名前順で先頭を採用する。`core.py:2054` 付近の作品別フォルダーにも対応した。
- 移植版は保存先直下の作者ZIPだけを探索し、`_PAGE` と `_FOLDER` の拡張子にGIFがなかった。監督が確認した6件はいずれも `題名(作品ID).gif`。合成ZIPでPNG 257件とGIF 6件の合計263件を確認した。8作者41件すべての実ファイルの内訳は未確認。作品IDがない名前や、ページ番号と区別できない末尾の数字から作品を推定する変更はしていない。

## 変更と境界

- `author_zip_catalog.py` と `author_storage.py` で、作者ID・作品ID・ページ番号ごとに保存先を記録する。ブックマーク、改名した作者、フォルダーとZIPに分かれたページを扱う。管理中の作品を優先し、別作者間の競合、同じ保存先内の曖昧な重複、欠番、不正なパスは採用しない。外部の一覧キャッシュの書込みを廃止した。
- `managed_downloads.py`、`managed_download_catalog.py`、`saved_media_guard.py` で一覧と画像検証を分けた。一覧の世代識別子は名前やサイズ、更新時刻、ZIP目次などから計算し、画像の寸法とSHA-256は未取得のままにする。サムネイルやビューアの要求時に対象ページを開き、リンク・境界・ファイル同一性・サイズ・形式・デコード・ハッシュ・隔離状態を確認する。検証結果の再利用時にも内容の一致を求める。未検証の一覧だけで作品を検証済みにしない。
- `viewer_gif.py` で元版の静止GIFとアニメーションGIFを扱う。フレーム数・画素数等の制限は維持し、既存のうごイラ保存では従来どおり無限ループを要求する。`library_models.py` と `composite_library.py` ではファイル名だけで分からない作品種別に、同一作者・作品の旧DBの種別を使う。
- `native_saved_artworks.py` は旧保存先でも一覧と検証結果を分け、再利用前に全ページの一致を確認する。`managed_capacity.py` とカタログは分割作品でも同じZIPを一度だけ数える。

## 合成計測

起動時の経路は `native_profile_activation.py:137` → `services.py:4744,4195` → `NativeSavedArtworks.build_startup` または `catalog_snapshot_priority` → `build_managed_library` → `_publish_managed_library`。タブ選択は `ui/shell.py` の `DemoShell.show('library')` → `ui/library_view.py` の `render_authors` → 代表サムネイルの取得に進む。初回選択以前に完了し得る処理を分けて測った。

同一の合成ツリーに47作者のZIP 5,713作品と、3作者のフォルダー 2,743作品を置いた。フォルダーの内訳は1,927作品8,941ファイルと、各408作品408ファイルの2作者。画像は69バイトのPNG。毎回読取り専用の作者ストレージ、検証状態、サービス、NiceGUIのテスト用Clientを作り直した。旧DBの併合なし。OSキャッシュは消していない。Python 3.13.11、Pillow 13.0.0、NiceGUI 3.18.0。下表は各段階の5回中央値（ms）。合計は各回で合算してから中央値を取った。

| 処理 | 変更前 5,713作品 | 変更後 8,456作品 |
| --- | ---: | ---: |
| 外部の保存先を探索 | 928.97 | 534.61 |
| その他の起動時スナップショット処理 | 224.50 | 42.01 |
| カタログ構築・作者別容量集計 | 5,712.13 | 295.66 |
| サービスへの反映 | 180.04 | 11.31 |
| タブ選択から作者カード構築まで | 46.83 | 48.93 |
| 代表サムネイル取得（47枚 → 50枚） | 1,209.97 | 652.32 |
| **タブ選択から代表サムネイル取得完了まで** | **1,295.64** | **702.72** |
| 探索開始から代表サムネイル取得完了まで | 8,430.58 | 1,663.59 |

タブ選択以降の5回の実測値は変更前が1,338.34、1,311.83、1,295.64、1,232.92、1,216.20 ms、変更後が791.91、689.85、735.83、699.56、702.72 ms。比較元は一時領域の `baseline/src` をpytestの `pythonpath` に指定し、読込み元と作品数を確認した。

探索の改善は、ZIPの各画像を初回に展開・検証していた処理をページ要求まで遅らせた効果を含む。別の1,000作品ZIPでは探索が154.24 ms（前回の内訳で作品ごとの処理143.97 ms）から31.45 msになった。カタログ構築ではZIP容量のためのファイル確認を作品ごとに繰り返さず、探索で得たサイズを用いる。コピーの重複も除去した。サムネイル取得時は世代・隔離状態の確認を読取り前後にまとめた。変更後もこの合成条件ではサムネイル取得がタブ選択後の時間の大半を占める。

実アプリと実データは使用していない。タブ以降はサーバー側の画面構築と、表示した各作者の代表サムネイルを `catalog.get(..., 'thumb')` で直列に取得する時間。HTTP転送、ブラウザーの画像デコード・描画、1,500 msの安定判定は含まない。実測の2,077 msから941 ms以下になったかは、同じ実機条件での再測定が必要。

## 試験記録

変更前の4ファイルの実行は49成功・3失敗。作者フォルダー、破損ZIP併存、ZIP一覧の全画像読取りを再現した。GIFの静止・動画、分割保存、旧DBの漫画種別、旧保存先の再利用、分割時の容量、入れ子の配置も修正前に失敗を確認した。新規回帰ファイル全14件では、実際のLibraryViewによる検索・作者詳細・ページ選択、ASGI経由のGIF本体とMIME、ハードリンクと差し替えの拒否、未検証状態の保持を含む。

最終結果は440件中438成功、失敗0、スキップ2（144.11秒）。`test_legacy_managed_startup.py:337` と `test_managed_downloads.py:252` はシンボリックリンクを作成できずスキップ。ハードリンクと再解析ポイント属性の拒否は成功した。既存の `managed_viewer_page.py:52` の非推奨警告が12件。試験途中で不足していたPlaywright 1.64.0、WebP読取りに必要なPillow 13.0.0は一時領域だけに導入した。

実行対象は以下の27ファイル。合成データ用ディレクトリを `TEMP`、`TMP`、pytestの `--basetemp` に指定し、`python -m pytest -q -p no:cacheprovider --tb=short` で実行した。

```text
tests/test_library_folder_regression_20261228.py
tests/test_author_storage_20261219.py
tests/test_pv_rev6_zip_tail_20261220.py
tests/test_composite_library.py
tests/test_d5_legacy_discovery_reopen.py
tests/test_similarity_uncached_reads_20261225.py
tests/test_native_saved_artworks_rev18.py
tests/test_library_view.py
tests/test_managed_download_catalog.py
tests/test_native_media_startup_20261219.py
tests/test_rev27_archive_manga.py
tests/test_d6_viewer_gif_http.py
tests/test_pv_prepass_20261220.py
tests/test_pv_rev4_zip_20261220.py
tests/test_next2_zip_age.py
tests/test_d2_unread_ledger.py
tests/test_d1_saved_preload_boundary.py
tests/test_d2_derived_tags.py
tests/test_d2_similarity_candidates.py
tests/test_duet_startup_media_boundary.py
tests/test_internal_verification_boundary.py
tests/test_unverified_exposure_boundary.py
tests/test_legacy_managed_startup.py
tests/test_d3_startup_retained.py
tests/test_zip_resume_identity.py
tests/test_zip_resume_speed.py
tests/test_managed_downloads.py
```
