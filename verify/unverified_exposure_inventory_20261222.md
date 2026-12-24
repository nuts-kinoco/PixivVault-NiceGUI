# 保存メディアの公開経路（候補 B の調査、未完）

対象: `0b5d1a2c07048ad4eb3f316ebaedb13617fd443d` の元の状態と、その後の作業ツリー。ここでの「個別照合」は呼び出し時の照合であり、背景検証の統一状態を参照することを意味しない。下の最初の表は候補 B の状態を記録する。

| 消費箇所 | 主な経路 | 検証状態の見方 | 候補 B の扱い |
| --- | --- | --- | --- |
| 静止画の初期ライブラリ | `NativeSavedArtworks.build_startup` → `catalog_snapshot_priority` | 優先・延期 ID と優先領収書 | 延期分をスナップショットから除外 |
| 静止画の背景検証後ライブラリ | `NativeMediaStartup._run_background` → `refresh_library_snapshot` | 全件確認後に再構築 | 個別照合。状態照会口はなし |
| 旧保存先の静止画 | `NativeSavedArtworks.build` → `_snapshot` | 対象保存先の tolerant snapshot | 個別照合。旧保存先ありでは初期にも全件照合 |
| 管理保存の一覧 | `build_managed_library` → `ManagedDownloadCatalog` | 呼び出し元のスナップショット | 初期は優先分。別の snapshot 呼び出しも要確認 |
| 管理保存のビューア | `managed_viewer_page` → `verified_saved_receipt` → `read_saved_page` | receipt と各ページの照合 | 個別照合。延期状態を直接照会しない |
| 管理保存のページ書き出し | `viewer_exports` → `read_saved_page` | ページと receipt の照合 | 個別照合。延期状態を直接照会しない |
| 管理保存の類似検索 | `managed_similarity` → `verified_saved_receipt` → `read_saved_page` | receipt 世代と各ページ | 個別照合。延期状態を直接照会しない |
| 管理保存の author ZIP | `legacy_zip_export` → `catalog_snapshot` → `read_saved_page` | 全件 snapshot と各ページ | 個別照合。延期状態を直接照会しない |
| 静止画の投影・書き出し | `SaveExports._static_page_state` → `verified_saved_receipt`; `_run_static_projection` → `read_saved_page` | 全ページ照合・世代とページ | 個別照合。延期状態を直接照会しない |
| ブックマーク書き出し | `SaveExports.scan_media` → `ugoira.current` / 静止画 receipt | 呼び出された各 owner の照合 | うごイラは延期状態を直接照会しない |
| 作者メディアの保存済み判定 | `author_media` → `verified_saved_receipt` / `ugoira.current` | 個別 owner の照合 | うごイラは延期状態を直接照会しない |
| うごイラ一覧 | `saved_ugoira_library` → `RetainedUgoiraLibrary.library` → `PracticalUgoiraJobs.library` → `_completed_jobs` / `entry` | job 完了状態と各出力の個別照合 | 延期 job も `_completed_jobs` から露出する |
| うごイラ直接取得 | `PracticalUgoiraJobs.current` → `_completed_jobs` → `entry` | job 完了状態と各出力の個別照合 | 延期状態を直接照会しない |
| うごイラ再生 | `play_saved_ugoira` → `RetainedUgoiraLibrary.playback` → `PracticalUgoiraJobs.playback` → `current` | current と保存データの再照合 | 延期状態を直接照会しない |
| うごイラの保存済み件数 | `services` → `ugoira.saved_work_keys` → `_completed_jobs` → `_verify_count_receipt` | receipt とサイズ等 | 延期状態を直接照会しない。payload 全体照合ではない |
| 拡張機能のうごイラ判定 | `extension_application` → `ugoira.library` | library の個別照合 | 延期状態を直接照会しない |
| 旧保存先のうごイラ | `_RetainedUgoira` → 再利用された `entry` / `library` / `playback` | 旧所有者の個別照合・DB 変更確認 | 背景状態との共通問い合わせなし |
| 管理保存の quarantine | `managed_quarantine` → `read_saved_page` / `_read_saved_page_proof` | receipt とページ、保全用内部手続 | `_read_saved_page_proof` 直呼びあり。内部検証と公開を区別する必要 |
| 旧保存先の quarantine・類似検索 | `legacy_quarantine`, `legacy_similarity_inputs` → local catalog | 各 local reader の照合 | 共通問い合わせなし。実際の全入口は未確認 |
| ローカルサムネイル | `local_media_adapter` → local catalog / thumbnail cache | thumbnail は標本照合、view/original は全バイト照合 | 保存保全の全件検証とは別。詳細な呼び出し網羅は未確認 |
| キュー・失敗リスト | `services` と各 job / failure adapter | job 状態と各取得先 | 完了表示と保存済み扱いの区別、全経路は未確認 |
| バックアップ・その他 export | `save_exports`, `bookmark_projection`, `author_storage` 等 | 経路ごとの receipt / owner | 全書き出し・低レベル読み出しの追跡は未完 |

優先分は各優先検証または保守的キャッシュで確認し、延期分は確認完了まで公開しない必要がある。静止画の初期 snapshot は延期分を除くが、上記の個別入口に背景検証の単一状態問い合わせはない。うごイラの延期 ID は `_background_recover_steps` で取り出した時点で元の属性から消えるため、その属性のみを公開側の状態として使えない。背景失敗・中断時には既存の `require_verified_startup` がサービス操作を停止するが、owner 直接利用の統一境界ではない。

## 次の実装で守るべき境界

`AuthorStorage.publish_media` は、新しく生成したまだ job 状態を `done` にする前の出力について `ugoira_snapshot(..., entry=entry)` を使う。同関数は再生時の `media_reader` 経由でも使用される。したがって job 完了状態を一律に要求するだけでは正規の保存が壊れる。また、検証内部が使う `_read_saved_page_proof` と外部への `read_saved_page` を同一視すると復旧・保全処理を阻害する。検証者がその世代について取得した検証結果と、消費者が同じ世代を公開できる状態とを区別し、消費者への低レベル入口を構造試験で網羅する必要がある。

## 前回 WIP 時点の実行結果

- `tests/test_unverified_exposure_boundary.py`: 候補 B で 8 失敗、1 合格。完了一覧・件数・ライブラリ・current と直接 entry / playback / snapshot、および検証完了時の解除をメモリ上の最小 job で調べた。payload 読み出しは失敗用の stub で検出しているため、各失敗は個別の呼び出し口に延期状態の確認がないことを示し、実際のファイル内容の露出を証明するものではない。
- `tests/test_duet_startup_media_boundary.py tests/test_startup_media_no_images.py tests/test_a5_nonviewer_focus_browser.py`: 63 合格。Python の通信 audit とブラウザのローカル閉鎖 proxy / DNS 制限を使い、loopback 以外の通信を禁止した。
- 使用: `S:\Projects\PixivVault-NiceGUI\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --basetemp S:\Work\_tmp\PV\codex\focus-return-run\<run> ...`、`PLAYWRIGHT_BROWSERS_PATH=%USERPROFILE%\AppData\Local\ms-playwright`。
- 製品コードの修正・単一問い合わせ口・静止画を含む全消費箇所の構造試験・修正版合格は未実施。棚卸しと回帰試験も未完で、これは原受入ではない。

## 実装後の対応表

`boundary` は `tests/test_unverified_exposure_boundary.py`、`duet` は `tests/test_duet_startup_media_boundary.py` を示す。`AST` は `boundary::test_low_level_saved_media_call_sites_are_audited` による直接呼び出しと、主要な保存媒体モジュールの `_read_bounded` 利用箇所の静的検査であり、動的解決や任意の生ファイルアクセスの網羅を証明しない。「間接」は境界を通ることのコード調査と境界単体試験であり、その行の UI・実ファイルを使った通し試験ではない。

| 消費・内部処理 | 今回の状態の口または対象外の根拠 | 対応する検証 |
| --- | --- | --- |
| 静止画の初期ライブラリ | `catalog_snapshot_priority` が世代別に状態登録、延期分は除外 | `boundary::test_priority_image_is_released_only_after_its_background_check` |
| 静止画の背景検証後ライブラリ | `_receipt` の全件照合が同じ世代の保留を解除 | 同上、`duet::test_background_completion_publishes_full_snapshot_even_without_corruption` |
| 旧保存先の静止画 | 保存先ごとの全ページ snapshot。背景延期の対象外 | 間接: `boundary::test_image_receipt_requires_whole_generation_before_cheap_reads`、旧保存先の実ファイル試験は未実施 |
| 管理保存の一覧 | 初期は priority snapshot、以後は `_receipt` で照合 | 間接: priority 試験、AST |
| 管理保存のビューア | `verified_saved_receipt` / `read_saved_page` → `_receipt` | 間接: image receipt 試験、AST |
| 管理保存のページ書き出し | `viewer_exports.source` → `read_saved_page` → `_receipt` | 間接: image receipt 試験、AST |
| 管理保存の類似検索 | `verified_saved_receipt` / `read_saved_page` → `_receipt` | 間接: image receipt 試験、AST |
| 管理保存の author ZIP | `catalog_snapshot` 全照合と `read_saved_page` | 間接: image receipt 試験、AST |
| 静止画の投影・書き出し | 全ページ照合と `read_saved_page` | `duet::test_export_requires_full_receipt_verification`、AST |
| ブックマーク書き出し | うごイラは `current` → `_completed_jobs` / `ugoira_snapshot`、静止画は `_receipt` | boundary の `current`・`export`・image receipt、AST |
| 作者メディアの保存済み判定 | うごイラ `current` と静止画 receipt | 間接: boundary の `current`・image receipt、AST |
| うごイラ一覧 | `_completed_jobs` が共通状態を照会し延期・破損を除外、既存通知を確認中にする | boundary の `library`、`test_a5_nonviewer_focus_browser.py::test_ugoira_library_shows_pending_until_verification_finishes` |
| うごイラ直接取得 | `_completed_jobs` と `entry` の世代照会 | boundary の `current`・`entry` |
| うごイラ再生 | `playback` と `current` の世代照会 | boundary の `playback` |
| うごイラの保存済み件数 | `_completed_jobs` の後に軽量 receipt 確認 | boundary の `count` |
| 拡張機能のうごイラ判定 | `ugoira.library` → `_completed_jobs` | 間接: boundary の `library`、AST |
| 旧保存先のうごイラ | 同じ `entry` / `playback`、旧所有者の逐次全照合 | 間接: boundary の `entry` / `playback`、旧保存先の実ファイル試験は未実施 |
| 管理保存の quarantine | 一覧 metadata・移動復旧・保全 proof は内部レシートを使用。公開ページ・隔離対象の選択は従来の門を通す | `test_internal_verification_boundary.py` の restore / listing / reuse、AST の内部例外一覧 |
| 旧保存先の quarantine・類似検索 | 旧 local catalog と保全手続。管理保存の背景延期に含まれない | AST の local 読取一覧。個別通し試験は未実施 |
| ローカルサムネイル | 旧 local catalog は起動時の管理保存延期に含まれず、サムネイル専用 cache を使用 | AST の local 読取一覧。cache の画像試験は未実施 |
| キュー・失敗リスト | 完了行と「保存済み」案内は `saved_job_verification` を照会し保留・破損・失敗を表示。失敗 CSV はメディア payload を含まない | `boundary::test_completed_queue_job_uses_verification_state`、`test_a5_nonviewer_focus_browser.py::test_queue_shows_pending_until_saved_ugoira_is_verified` |
| バックアップ・その他 export | `viewer_exports` と `SaveExports` は上記の共通境界。旧 backup history は別の legacy catalog | 間接: image receipt 試験、AST。旧 backup UI の通し試験は未実施 |
| うごイラ生成・復旧 | `require_ugoira_generation` は未完了 job を通常消費から拒否し、生成者だけ `producing` として通す | `boundary::test_producer_entry_is_not_public_until_job_finishes`、AST の生成者一覧 |
| 静止画の世代交換 | 照合した `(receipt path, digest)` と異なる世代は保留 | `boundary::test_verification_result_is_bound_to_generation[image]` |
| うごイラの世代交換 | job ID と receipt を照合。旧結果の成功を別 receipt に使わない | `boundary::test_verification_result_is_bound_to_generation[ugoira]` |
| 背景失敗・中断 | 起動 tracker 全体を失敗状態にし、直接の owner 照会も拒否 | `boundary::test_failed_startup_blocks_direct_owner_queries`、duet の失敗・中断試験 |
| 個別うごイラ破損 | 他 job の検査を継続し、当該 job を一覧から除外 | `duet::test_one_corrupt_ugoira_is_demoted_without_blocking_valid_jobs` |
| 表示枠外の完了うごイラ | 受付履歴の retained job も起動時に保留登録、後で個別検証 | `boundary::test_retired_completed_job_is_deferred_before_startup_publication` |
| 枠外うごイラの破損 | 履歴は `reconcile_completed` で変更できなくても検証結果を破損と記録 | `boundary::test_corrupt_retired_job_stays_hidden_when_job_history_cannot_be_demoted` |
| 未登録うごイラの件数 | 安全なキャッシュや全件検証がまだない場合はその場で `entry` を全照合 | `boundary::test_untracked_completed_job_is_fully_checked_before_count` |
| MP4 → GIF 切替通知 | `fallback_message` が未登録・保留・破損・全体失敗なら receipt を読まず通知しない | `boundary::test_pending_ugoira_fallback_notice_does_not_open_receipt`、AST |
| 初期スキャン前の未登録世代 | 初期スキャン完了までは未知の静止画・うごイラを確認中とし、スキャン内部だけ非公開の receipt 調査を許す | `boundary::test_untracked_saved_generation_is_pending_until_initial_scan_finishes`、`boundary::test_initial_receipt_scan_is_separate_from_consumer_reads`、AST |
| 呼び出し元から渡された未登録うごイラ | `ugoira_snapshot` は `current` でその世代を全照合し、照合した entry と一致した場合だけ読む | `boundary::test_untracked_supplied_ugoira_entry_is_rechecked_before_export` |
| 正常な新世代への保存・復旧 | 静止画は照合後の世代 index 公開成功時、うごイラは生成者の照合・保存成功時に共通状態を更新 | `boundary::test_newly_published_generation_replaces_corrupt_state`、AST の公開箇所一覧 |
| 作者ごとの保存済み件数 | うごイラの保留がある間は集計値を返さず既存の保留表示にし、背景完了後に再集計 | `boundary::test_saved_author_count_stays_pending_for_deferred_ugoira`、`boundary::test_shell_refreshes_author_counts_when_background_finishes` |

残り: 上の「未実施」の通し試験、任意ファイル読み出し・動的な呼び出しの棚卸し、全表行の実動作と製品原受入は未完。上の AST 検査のみで全消費箇所が口を通ると断定しない。

## PR21 の内部保全経路（候補 C の後続）

`_receipt_for_internal_proof` は receipt の構造・所有先と呼び出し側の digest / ページ照合を維持し、背景検証の保留による公開拒否だけを内部保全のために迂回する。全体失敗時の停止は維持する。公開用 `read_saved_page` と quarantine の新規選択 `_verified_item` は従来の門を通り、内部メソッドの呼び出し場所は AST 試験で列挙する。

| 経路 | 状態の門の扱い | 対応試験 |
| --- | --- | --- |
| quarantine 復元 | 内部 receipt とコピーの proof を照合し、遷移前にも確認する。公開は別途制限 | `test_pending_move_restore_completes_without_stranding_operation`、`test_restore_preflight_failure_leaves_retryable_state`、`test_already_restoring_operation_can_resume_while_pending` |
| 容量計測 | 内部 receipt と個々の画像 bytes / 所有 binding を照合。ページを返さない | `test_pending_capacity_checks_owned_bytes_without_exposing_page`、`test_pending_internal_capacity_still_rejects_changed_bytes` |
| 更新保存の除外ページ再利用 | 内部 proof 読取を使い、保存済み bytes と digest を照合。公開用の取得は拒否 | `test_pending_excluded_page_can_be_reused_in_save_without_fetch`、`test_pending_excluded_page_is_reused_by_actual_author_update` |
| quarantine 一覧の metadata | 保全一覧の receipt metadata を内部読取。作品ページの公開とは区別 | `test_pending_quarantine_listing_keeps_metadata` |
| 作者 ZIP の所有証明 | 内部 receipt の証拠と ZIP member の名前・長さ・digest の一致を要求。保留を所有競合に誤分類しない | `test_pending_author_zip_ownership_uses_receipt_proof` |

旧候補 `0f28c9b1`: 5 経路とも失敗を再現（`fix10/r-1` の復元・容量・一覧・所有証明、`fix10/r-2` の除外ページ proof）。修正後は `fix10/r-7` の隔離実ファイル・既存 quarantine・作者保存・公開境界・起動試験が 130 合格（12 deprecation warnings）、追加した既存 restoring の再開と破損拒否を含む `fix10/r-8` が 9 合格。テストごとの小さな合成ファイルのみを使用し、無効なローカル proxy と conftest の保護を適用した。旧候補を対象とした Duet の GO は、この後続コミットの原受入を意味しない。

## 今回の実行結果

- 旧候補 B の前回回帰試験: 8 失敗・1 合格。今回の追加調査で、枠外履歴・未登録件数・枠外破損・初期スキャン前・作者件数の計 7 ケースも、それぞれ修正前に失敗を確認した。
- `fix9b-final5`: boundary、duet、画像なし起動、native 起動の隔離 fixture、フォーカスの headless ブラウザ、ブックマーク cache の選択 2 ケースをまとめて 150 合格。Python の非 loopback 通信監査と browser の閉鎖 proxy / DNS 制限を適用。
- 全体試験後は AST 試験だけを変更し、内部専用の引数を定数以外で渡す呼び出しも監視対象とした。その AST 試験は `fix9b-v` で 1 合格。製品コードは全体試験時から変更していない。
- 実画像を生成する既存試験、旧保存先や quarantine の実ファイル通し試験、全行の独立した UI / Native 原受入は未実施。旧候補の結果を今回の合格に流用しない。
