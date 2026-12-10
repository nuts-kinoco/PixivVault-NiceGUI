# PixivVault NiceGUI

PixivVault の NiceGUI 移植版です。現在の候補には未解決の受入項目があり、製品全体の完成や公開準備完了は確認されていません。状況は [引渡し](HANDOFF.md) と [既知の課題](KNOWN_ISSUES.md) を参照してください。

## 実行

Python 3.13 が必要です。隔離した環境でリポジトリのルートから `pip install -e .` を実行し、`python -m pixivvault_nicegui` で起動します。既定は合成デモです。起動オプションは `python -m pixivvault_nicegui --help` で確認できます。実データや通信を伴う操作は、対象と保存先を確認してから行ってください。

全体単体テストの最終結果は別途。過去のテストや画面確認は、それぞれの候補と条件に限定されます。
