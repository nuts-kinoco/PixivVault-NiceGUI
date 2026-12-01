# 夜間統合の別系統レビュー範囲

比較基点は `a93cd2fad409f59b304cd57872dfc7485ffaf804`。対象は `night2-merge3-20261201` の製品・試験コード `efe6d43f36734127b486294c245d2a8c96a78397` と、このファイルを含む提出候補。今夜の全差分は `git diff a93cd2fa..HEAD`。第3段の統合基点は `4088dd22`。元版を照合する際は、本人裁定を反映した [受入表](acceptance_20261201.md) と元 Flet の対応箇所を使う。

実装は OpenAI GPT 系の Codex。GPT 系 Sol の読取り検証は別担当の通常検証。監督が Anthropic または Google 系へ依頼する独立レビュー、実機、製品受入、フェーズ出口は未判定。

## 読む順序

| 優先 | 主に読むファイル | 原受入と確認点 |
| --- | --- | --- |
| 1 借用・認証・取得停止 | [external_vault_transport.py](../src/pixivvault_nicegui/external_vault_transport.py)、[external_vault.py](../src/pixivvault_nicegui/external_vault.py)、[viewer_metadata.py](../src/pixivvault_nicegui/viewer_metadata.py)、[author_browse_view.py](../src/pixivvault_nicegui/ui/author_browse_view.py) | 通常ランキングと作者の続きは元の借用枠。App GET は借用認証、Web 詳細・ページ一覧と CDN は認証なし。本人のブクマ・フォローは既存本人操作。公開→保存済み切替・期限・停止後の送信抑止、取消で失敗数を加算しない条件、払出し制限と OAuth 結果の保全、送信意図保存後の再確認、未送信 INVALID・ONLINE の再開と未知送信の重複防止。`test_borrow_browsing_wire.py`、`test_borrow_viewer_stage2.py`。 |
| 2 取得停止と起動・所有者 | [native_startup.py](../src/pixivvault_nicegui/native_startup.py)、[native_profile_activation.py](../src/pixivvault_nicegui/native_profile_activation.py)、[services.py](../src/pixivvault_nicegui/services.py)、[p6_network_review.json](../tools/p6_network_review.json) | ロック待ち直後の設定変更、読取中の終了・取消、停止スコープの公開と起動時の S:、URI 受付と共有停止。旧版の DL 間隔の検証と要求への適用は `preferences.py` と `request_policy.py`。小説ブックマークは取得時と配置時の所有者を照合し、端末にある本人データを保つ。通信先・認証・停止は第3段の目録照合記録へ。 |
| 3 保存整合・旧データ互換 | [managed_generations.py](../src/pixivvault_nicegui/managed_generations.py)、[save_exports.py](../src/pixivvault_nicegui/save_exports.py)、[library_repository.py](../src/pixivvault_nicegui/library_repository.py)、[local_media_adapter.py](../src/pixivvault_nicegui/local_media_adapter.py) | キュー DB の書込みと世代証跡再走査、旧形式マーカーの再確認、同一性・巻戻し拒否。ZIP 受付失敗後の配置・再受付、アカウント境界、選択した凍結 DB と旧保存先の読み取り専用、履歴と索引の同時更新。共有画像キャッシュの消去範囲・0件・再生成も照合。通知の初期化は `notifications.py` と `tools/original_run/p6_original.py` で比較。 |
| 4 一覧と保存済み閲覧 | [ranking_source.py](../src/pixivvault_nicegui/ranking_source.py)、[ranking_view.py](../src/pixivvault_nicegui/ui/ranking_view.py)、[author_saved_gallery.py](../src/pixivvault_nicegui/ui/author_saved_gallery.py)、[library_media_registry.py](../src/pixivvault_nicegui/library_media_registry.py) | 非公開の表示と旧サムネイル失効、現在の AI 除外条件でも既出カードを非公開にすること。通常の操作で開けないことと、画像カタログの判定を照合。保存済み ZIP の読書位置・復帰・デコード後の確定、先読み上限と閉じた後の拒否。`test_borrow_browsing_hardening.py`、`test_author_shelf_rollout_20261201.py`。 |
| 5 おすすめ・画面の寿命 | [recommend_view.py](../src/pixivvault_nicegui/ui/recommend_view.py)、[recommendation_state.py](../src/pixivvault_nicegui/recommendation_state.py)、[shell.py](../src/pixivvault_nicegui/ui/shell.py)、[view_lifetime.py](../src/pixivvault_nicegui/ui/view_lifetime.py) | R08・R10 の管理入口、作品・作者・棚操作後の取消、遅延した復帰の revision 検査。設定反映時に旧画面のハンドラーと操作ハブを閉じ、クライアント共通の終了処理を保持する。`test_x_ctx_recommend_20261118.py`。 |
| 6 既存の操作と表示 | [theme.py](../src/pixivvault_nicegui/ui/theme.py)、[preferences_view.py](../src/pixivvault_nicegui/ui/preferences_view.py)、[viewer_controller.py](../src/pixivvault_nicegui/ui/viewer_controller.py)、[ui_smoke_expectations.json](../tools/ui_smoke_expectations.json) | 消えた入口・文言の復活、原操作・判明情報の欠落、通常ランキングの変更が自分のランキングへ波及しないこと、既知のうごイラ種別・タグ・ブクマ数とページ順。2サイズ・2テーマの並置、画面の戻り時間の原条件は各枝の証拠。 |

主な試験は `test_w_fix3_journal_pair.py`、`test_u11_zip_contract.py`、`test_w_fix3_account_boundary.py`、`test_d9_legacy_runtime_settings.py`、`test_d9_legacy_save_root.py`、`test_shared_stop_busy_review_20261122.py`、`test_x_ctx_ranking_20261118.py` を加えて照合する。差分に含まれる全ファイルの一覧は `git diff --name-status a93cd2fa..HEAD`。表の対象外にある下位の配線・表示の差も、この範囲から辿る。

[第1段](acceptance_20261201.md#夜間統合第1段)、[第2段](acceptance_20261201.md#夜間統合第2段)、[第3段](acceptance_20261201.md#夜間統合第3段) の各受入記録に、候補と証拠を記載。公式45件の判断は項目ごとの条件で行う。実機、元版比較、C: 全域の未帰属差分はそれぞれの原証拠で判定する。
