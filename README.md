# PixivVault NiceGUI

PixivVault を NiceGUI へ移植した Windows 用デスクトップアプリです。pixiv の作品と小説を手元に保存し、ライブラリとして閲覧・整理します。非公式のツールで、pixiv とは関係ありません。利用は pixiv の利用規約の範囲で行ってください。

## 使い方

必要なもの: Windows 10/11(64bit)、WebView2 ランタイム。

1. [Releases](https://github.com/nuts-kinoco/PixivVault-NiceGUI/releases) から zip を取得し、書込みできる任意のフォルダーへ展開します。
2. `PixivVault-*.exe` を起動します。
3. 設定画面で保存先と Cookie ファイルを選びます。

設定と台帳は既定で `%LOCALAPPDATA%\PixivVault-NiceGUI-Profile` に置かれます。

### 絵柄の解析(任意)

絵柄の解析と学習には解析モデル `egara_bb.onnx` が必要です。配布 zip には含まれません。持っている場合は、展開したフォルダーに `models\egara_bb.onnx` として置いてください。解析は NVIDIA GPU を使う構成です。現在の版では学習結果の保存に S: ドライブのプロファイルが必要です([既知の課題](KNOWN_ISSUES.md))。

## ソースから実行

Python 3.13 が必要です。

```powershell
pip install -e .
python -m pixivvault_nicegui --help
```

引数なしの起動は合成データのデモです。

## 既知の課題

[KNOWN_ISSUES.md](KNOWN_ISSUES.md) を参照してください。
