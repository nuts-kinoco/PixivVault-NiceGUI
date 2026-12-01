# 夜間統合第1段の別系統レビュー範囲

対象の製品・試験コードは `night2-merge-20261201` の `e5326e1af96c39f4c7f0329ed9606e32b1eac79d`。比較基点は `1997f13154901bdce9cbb2572e6027d5e3d8bd39`。デザイン `d6567d2f`、安全 `e4beeaa8`、同等性 `1797636c` の順に統合した。実装元は Codex（OpenAI / GPT 系）。独立判定は監督から Anthropic または Google 系へ依頼する。Sol の別担当検証は GPT 系の通常検証として記録する。独立レビュー、実機、出口は未判定。

## 重点

| 領域 | 変更と照合先 | 確認する境界 |
| --- | --- | --- |
| 保存データ・ZIP・再受付 | [save_exports.py](../src/pixivvault_nicegui/save_exports.py)、[card_actions.py](../src/pixivvault_nicegui/ui/card_actions.py)、[services.py](../src/pixivvault_nicegui/services.py)、[job_service.py](../src/pixivvault_nicegui/job_service.py) | ZIP 受付の書込失敗を既存の分類で記録し、保存済みレシートとブックマーク配置を維持する。次回スキャンで受付を照合する。失敗・停止を確認した後の同じカードの再受付、処理中・受付未確認での操作 ID 維持、旧履歴と新規レシートの照合。 |
| 保存データ・キャッシュ・推薦管理 | [shared_image_cache.py](../src/pixivvault_nicegui/shared_image_cache.py)、[preferences_view.py](../src/pixivvault_nicegui/ui/preferences_view.py)、[recommendation_state.py](../src/pixivvault_nicegui/recommendation_state.py)、[recommendation_acquisition.py](../src/pixivvault_nicegui/recommendation_acquisition.py)、[recommend_view.py](../src/pixivvault_nicegui/ui/recommend_view.py) | 所有内の削除、0件・失敗・再生成と元保存の保持。非表示の作品・作者・もっと見る一覧と復帰、旧DBの既知名・ID代替、読み取り専用境界。 |
| 認証・アカウント | [managed_novel_jobs.py](../src/pixivvault_nicegui/managed_novel_jobs.py)、[services.py](../src/pixivvault_nicegui/services.py)、[save_exports.py](../src/pixivvault_nicegui/save_exports.py)、[pixiv_read_client.py](../src/pixivvault_nicegui/pixiv_read_client.py)、[bootstrap.py](../src/pixivvault_nicegui/bootstrap.py) | 小説一覧の取得時に検証したアカウントと配置先の所有者が一致する場合の記録、別・未設定アカウントでの読み取り結果、Cookie リーダーの作成と閉鎖、既存マーカーの証跡。 |
| 取得停止・ロック | [native_startup.py](../src/pixivvault_nicegui/native_startup.py)、[native_profile_activation.py](../src/pixivvault_nicegui/native_profile_activation.py)、[managed_network_stop_shared_transport.py](../src/pixivvault_nicegui/managed_network_stop_shared_transport.py)、[p6_network_review.json](../tools/p6_network_review.json) | 最終ロック待ちとプロファイル保存の競合、読取中の取消・終了、再確認結果と停止スコープの公開順序、旧保存先の保護、401/403/429 の既存停止。小説の3参照は同じ取得停止付きリーダーを使い、Pixiv ホームは明示クリックで開く。 |
| 並行処理・画面寿命 | [shell.py](../src/pixivvault_nicegui/ui/shell.py)、[view_lifetime.py](../src/pixivvault_nicegui/ui/view_lifetime.py)、[pixiv_action_buttons.py](../src/pixivvault_nicegui/ui/pixiv_action_buttons.py)、[native_profile_activation.py](../src/pixivvault_nicegui/native_profile_activation.py) | 設定反映で置き換わる画面・操作ハブの解放、クライアント共通の終了処理の保持、実際の `Client.delete()` での登録順、処理中の所有者・参照先の切替。 |

重点回帰は `tests/test_u11_zip_contract.py`、`test_w_fix3_account_boundary.py`、`test_x_ctx_ranking_20261118.py`、`test_ae_shared_actions_20261119.py`、`test_x_ctx_recommend_20261118.py`、`test_first_cookie_20261130.py`、`test_shared_stop_busy_review_20261122.py`。統合候補の実測と枝別証拠への参照は [受入記録](acceptance_20261201.md#夜間統合第1段)。
