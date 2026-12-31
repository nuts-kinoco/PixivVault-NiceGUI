# UI/UX 例外台帳（2026-11-24 改訂基準に基づく凍結項目）

- 記録日: 2026-12-30
- 根拠仕様: `docs/UIUX_AUDIT_SPEC_20261122.md` §C（2026-11-24 改訂: 致命的なもの以外は理由つきで例外台帳に記録して凍結）
- 出典データ: `S:\Work\PV\neon-measure-20261230\uiux\REPORT.md`（対象候補版: `PixivVault-67819f2f054f.exe`、コミット `67819f2f054fdd1ad9d5252f7eccb00a8f5ee97a`、2026-12-30 17:26〜18:00 JST 実施）

本台帳に記載した数値・箇所・文言は、上記 `REPORT.md` の実測値のみを使用しています。

## 例外として凍結する項目一覧

| 項目 | しきい値（SPEC.md） | 実測値・内容（REPORT.md） | 該当箇所・画像名 | 今回修正しない理由 |
|---|---|---|---|---|
| **A1** | 通常文字コントラスト `4.5:1` 以上（不可読 `<3.0:1` は 0 件） | ライトモードの `マイブックマーク` にて、画像取得失敗カードの代替文言 `'画像を取得できませんでした'` のコントラスト比が **3.59:1**（通常文字しきい値 `4.5:1` 未満。ただし `3.0:1` 以上であり不可読ではない）。 | `contact_tabs_1280x800_light.png` `[R2C4]`（`screens/1280x800_light_tab09_bookmarks.png`、最上段 2 列目カード中央付近）、`contact_tabs_1920x1080_light.png` `[R2C4]`（`screens/1920x1080_light_tab09_bookmarks.png`、同位置） | `3.0:1` 以上で不可読ではない（致命的な不可読 `<3.0:1` は 0 件）。 |
| **A3** | コントロール最小サイズ `<20px` | `ダウンロード` 一括選択チェックボックス `16×16px`・進捗バー `h=17px`、`画集ビューア` `縮小`/`拡大` `14×28px`。 | `contact_dialogs_1280x800_dark.png` `[R2C4]` 右上（ほか `ダウンロード` タブ） | SPEC.md §C に基づく例外台帳記録対象であり、致命的な表示破綻（操作不能・文字切れ・不可読）ではないため凍結する。 |
| **A4** | 下部固定要素とスクロール一覧最下行の重なりなし | `ダウンロード` タブ下端の固定領域 `ダウンロード進捗の詳細` と一覧最下表示行・`☆自動監視の切り替え` に 8〜17px、`閲覧履歴` ダイアログ下端の `履歴の削除を開く`・`CSV出力`・`閉じる` と履歴一覧最下行・`Pixivで開く…` に 7〜30px の重なり検出。 | `contact_tabs_1280x800_dark.png` `[R1C1]` 下端、`contact_dialogs_1280x800_dark.png` `[R1C3]` 下端（ライト・1920×1080 も同様） | 1 回目の確認どおり変更しない。実機の 7〜30px はスクロール範囲外の要素の矩形による見かけの重なりであり、最下部スクロール後も操作可能。 |
| **A8** | 文字サイズ `<11px` | ギャラリーカード補助メタデータ `9.5〜10.5px`。 | ギャラリーカード補助メタデータ | SPEC.md §C に基づく例外台帳記録対象であり、致命的な表示破綻ではないため凍結する。 |
| **A13** | 無名ボタン | `閲覧履歴` 内 1 件、`640×400` ランキング内 7 件。 | `閲覧履歴`、`640×400` ランキング | SPEC.md §C に基づく例外台帳記録対象であり、致命的な表示破綻ではないため凍結する。 |

## 目視監査（`S:\Work\PV\uiaudit-20261230\REPORT.md`）の未修正・記録項目

以下は `S:\Work\PV\uiaudit-20261230\REPORT.md`（および H-2 の実機確認結果 `S:\Work\PV\uiaudit-20261230\VERIFY.md`）の内容のみを用いて記録する。

| ID | 重要度 | 扱い | 内容 | 該当箇所・画像名 | 理由・備考 |
|---|---|---|---|---|---|
| **H-2** | High | 直さず記録 | 640×400 の「ランキング（絞り込み展開）」で下段の「表示中の一覧を絞り込み」入力欄・「絞り込む」ボタン・「カードサイズ 大・中・小」の行が初期位置で下端から 8〜12px 切れて見える。 | `contact_zoom200_640x400.png` `[R1C3]`（`screens/640x400_dark_tab06_ranking.png`） | 親の固定高さ＋`overflow: hidden` ではなく `.pv-manual-panel` の `overflow: auto` スクロール領域であり、16px スクロールすれば全要素が完全表示され押せるため今回は直さず記録。 |
| **M-1** | Medium | 記録のみ | ヘッダーの「API切り替え」トグルスイッチのラベルが動作名のみで、現在どちらの API／モード選択中か判読できない。 | 全タブ・全ダイアログ共通（`contact_tabs_1280x800_dark.png` `[R1C1]`、`contact_tabs_1280x800_light.png` `[R1C1]`） | `REPORT.md` からの記録のみ。 |
| **M-2** | Medium | 記録のみ | ヘッダー右上の青い数値バッジ（`32`／`34`）が 640×400 で警告バー下辺・目アイコン双方に重なり、1280×800 でも上端に張り付き余白がない。 | `contact_zoom200_640x400.png` `[R1C1]`/`[R1C2]`/`[R1C3]`/`[R2C1]`、`contact_tabs_1280x800_dark.png` 全画面 | `REPORT.md` からの記録のみ。 |
| **M-3** | Medium | 記録のみ | 「キュー」「失敗リスト」の保存先エラーが平文グレー文字で 1 行連結され、ライトモード「おすすめ」の中止警告バーも警告色を失っている。 | `contact_tabs_1280x800_dark.png` `[R1C2]`/`[R1C3]`、`contact_tabs_1280x800_light.png` `[R1C2]`/`[R1C3]`、`contact_tabs_1920x1080_light.png` `[R2C5]` | `REPORT.md` からの記録のみ。 |
| **M-4** | Medium | 記録のみ | タブ間で「カードサイズ切替」の順序・ラベル有無（重複整理だけ逆順 `小・中・大`）、「絞り込み」の様式・位置（5 種類混在）、見出し書体（明朝／ゴシック）が不統一。 | `contact_tabs_1280x800_dark.png` `[R1C1]`〜`[R2C5]` 全般 | `REPORT.md` からの記録のみ。 |
| **M-5** | Medium | 記録のみ | 「マイブックマーク」で適用中フィルタチップが見出しより上に置かれ、「絞り込み › (1)」も見出し左にあり、カードサイズ切替のためだけにほぼ空の 1 行がある。 | `contact_tabs_1280x800_dark.png` `[R2C4]`、`contact_tabs_1280x800_light.png` `[R2C4]`、`contact_tabs_1920x1080_dark.png` `[R2C4]` | `REPORT.md` からの記録のみ。 |
| **M-6** | Medium | 記録のみ | 「自動処理」ダイアログのダークモードで選択中タブより非選択タブの方が明るく見え、アコーディオン見出し左アイコンとラベルの間に約 40px の空白がある。 | `contact_dialogs_1280x800_dark.png` `[R1C1]`/`[R1C2]`、`contact_dialogs_1280x800_light.png` `[R1C1]` | `REPORT.md` からの記録のみ。 |
| **M-7** | Medium | 記録のみ | 「閲覧履歴」ダイアログ上端が背景ヘッダーのロゴ下部に食い込み、各カード下部の枠なし太字「Pixivで開く…」が作品タイトルより目立っている。 | `contact_dialogs_1280x800_dark.png` `[R1C3]`、`contact_dialogs_1280x800_light.png` `[R1C3]`、`contact_dialogs_1920x1080_dark.png` `[R1C3]`、`contact_dialogs_1920x1080_light.png` `[R1C3]` | `REPORT.md` からの記録のみ。 |
| **M-8** | Medium | 記録のみ | ライトモードで OFF トグルスイッチのノブ輪郭が背景に溶け込み、選択／主ボタンの配色が濃紺塗り・水色塗り・淡青塗り黒枠の 3 系統に分裂している。 | `contact_tabs_1280x800_light.png` `[R1C1]`/`[R1C2]`/`[R1C4]`/`[R1C5]`/`[R2C1]`/`[R2C2]`/`[R2C3]`/`[R2C5]` | `REPORT.md` からの記録のみ。 |
| **M-9** | Medium | 記録のみ | 「設定」ダイアログの破壊的操作（「画像キャッシュを削除」「学習状況をリセット」）に赤系スタイルがなく、中段フォームの縦余白が 4px 未満で詰まり、上段アコーディオン左端に余分な約 16px のインデントがある。 | `contact_dialogs_1280x800_dark.png` `[R1C4]`/`[R2C1]`/`[R2C2]`、`contact_dialogs_1280x800_light.png` `[R2C2]` | `REPORT.md` からの記録のみ。 |
| **L-1** | Low | 記録のみ | 「カスタムランキング」の空状態メッセージが画面上部と最下端に 400px 以上離れて二重表示されている。 | `contact_tabs_1280x800_dark.png` `[R2C2]`、`contact_tabs_1920x1080_dark.png` `[R2C2]` | `REPORT.md` からの記録のみ。 |
| **L-2** | Low | 記録のみ | 1920×1080 の「ダウンロード」タブだけ中央固定幅で左右に大きな余白（計 650px 以上）がある。 | `contact_tabs_1920x1080_dark.png` `[R1C1]`、`contact_tabs_1920x1080_light.png` `[R1C1]` | `REPORT.md` からの記録のみ。 |
| **L-3** | Low | 記録のみ | 1920×1080 ライトの「おすすめ」タブで「好みの傾向」タグ群の 3 行目上端が約 2px 見切れて覗いている。 | `contact_tabs_1920x1080_light.png` `[R2C5]` | `REPORT.md` からの記録のみ。 |
| **L-4** | Low | 記録のみ | 「重複整理」の空状態で更新アイコン `↻` が右端に孤立し、1280×800 で「注意事項を開く」だけ 2 行目へ折り返される。 | `contact_tabs_1280x800_dark.png` `[R1C4]`、`contact_tabs_1280x800_light.png` `[R1C4]` | `REPORT.md` からの記録のみ。 |
| **L-5** | Low | 記録のみ | 「取得停止の確認・回復」の閉じるボタン枠なし・見出し名称ズレ、および「画集ビューア」のボタン枠有無混在・読み込み中デザインの差異がある。 | `contact_dialogs_1280x800_dark.png` `[R2C3]`/`[R2C4]`、`contact_dialogs_1280x800_light.png` `[R2C4]`、`contact_dialogs_1920x1080_light.png` `[R2C4]` | `REPORT.md` からの記録のみ。 |
| **L-6** | Low | 記録のみ | 「ダウンロード」の青枠書類アイコンボタンとチェックボックス風アクションボタンの役割が分かりにくく、640×400 でソート順 `↓` が次行へ孤立折り返しする。 | `contact_tabs_1280x800_dark.png` `[R1C1]`、`contact_tabs_1280x800_light.png` `[R1C1]`、`contact_zoom200_640x400.png` `[R1C1]` | `REPORT.md` からの記録のみ。 |
| **L-7** | Low | 記録のみ | 「設定」「マイブックマーク」の 1 文字孤立改行、および「失敗リスト」操作ボタン列（枠なしグレー文字）の有効／無効判別性。 | `contact_dialogs_1280x800_dark.png` `[R2C1]`/`[R2C2]`、`contact_tabs_1280x800_dark.png` `[R1C3]`/`[R2C4]` | `REPORT.md` からの記録のみ。 |

## 640×400 全タブ調査（`S:\Work\PV\neon-a17-20261231\REPORT-MEASURE-3.md`）の未修正・記録項目

以下は `S:\Work\PV\neon-a17-20261231\REPORT-MEASURE-3.md`（対象版: `e022e55bbc80c75870f56dc882fae9ef78fdc074`、2026-12-31 実施）の固定 `640×400` 全タブ調査で検出された項目のうち、直さず記録する 2 件である。

| ID | 重要度 | 扱い | 内容 | 該当箇所・画像名 | 理由・備考 |
|---|---|---|---|---|---|
| **M3-1** | Low | 直さず記録 | 640×400 の「カスタムランキング」で操作行が内部コンテナで横に 22px 流れる（`.pv-tone-toolbar`: `scrollWidth=646 / clientWidth=624`、タグ入力行内 `.row.no-wrap`: `scrollWidth=67 / clientWidth=45`。`document` 全体の横スクロールは `640/640` でなし）。 | カスタムランキング（`src/pixivvault_nicegui/ui/theme.py` `.pv-personal-ranking > .pv-tone-toolbar`・`.pv-personal-tag-entry > .row`） | 全操作に到達可能（重なり 0・届かない操作 0）。起点（`source-0c2b`）から同じ CSS（`flex-wrap:nowrap; overflow-x:auto;`）であり今回の直し由来ではないため直さず記録。 |
| **M3-2** | Low | 直さず記録 | 640×400 の「ライブラリ（作品）」で見出し `[data-testid="library-detail-heading"]`（`.pv-library-detail-title`）が 2 行で切れる（`scrollWidth=216 / clientWidth=216`、`scrollHeight=49 / clientHeight=33`）。 | ライブラリ（作品）（`src/pixivvault_nicegui/ui/theme.py` `.pv-library-detail-title`、`src/pixivvault_nicegui/ui/library_view.py` `self.detail_title`） | 全文は `title` 属性（`self.detail_title.props['title']`）で読める。起点（`source-0c2b`）から同じ CSS（`-webkit-line-clamp:2; overflow:hidden;`）であり今回の直し由来ではないため直さず記録。 |

## 補足
- 本台帳の A1・A3・A8・A13 はいずれも 2026-12-30 実機一巡（`REPORT.md`）で「致命的破綻（不可読 `<3.0:1`・横スクロール・文字切れ・キーボード不可）0 件」と確認された範囲内の項目である。
