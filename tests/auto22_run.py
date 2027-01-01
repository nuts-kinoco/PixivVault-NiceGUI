"""Write the review ledger and bounded standalone component evidence; no product execution."""
import argparse
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
BASE = "9fae140997d1e25b8c523be3ae6f583a34f56306"
SOURCE_HASH = "afe997352c701c19a31d2f0cc90ae67e47374102f8c8edb9765429509452c327"
TEST = Path(__file__).with_name("auto22_local.py")
DIR = ROOT / "verify/auto22"
SKIP = {
"0234": "承認済みローカル候補と試験用旧DownloadViewが未確保。実候補の選択値とキュー件数は比較不能。",
"0230": "ギャラリーで実使用のローカル有効/無効項目を持つ承認済み素材が未確保。実画面とコールバックの組合せは未実施。",
}
LIMIT = {
"0011":"起点への復帰命令と通知閉鎖は確認。ネイティブのTab順、実フォーカス移動までは未観測。",
"0200":"旧失敗一覧の承認済み読取用DB、実メニュー未確保。共通ハンドラ単体では実画面の初期フォーカスは未証明。",
"0201":"旧失敗一覧の実メニュー未確保。実Escape/背景入力を観測していない。",
"0215":"旧読取専用一覧の表示データを用意できず、実件数や実ページ送りの描画結果は未観測。",
"1049":"承認済み画像対と既存読取失敗経路なし。画像成功/失敗の実描画とスケルトン切替は未観測。",
"0912":"承認済み実履歴と実DOMなし。閉鎖中のTab順、再表示の行選択は未観測。",
"0914":"承認済み実履歴・保存ビューアなし。行IDに沿った実フォーカス復帰は未観測。",
"0915":"実履歴でのマウス、キー、ホイールの実入力なし。JavaScript内の記録とスクロール判定のみ。",
"0677":"承認済み候補なし。抽出したローカルハンドラに限り、実カードの初期タブ位置は未観測。",
"0696":"ツールチップ解除とEsc記録クリアは確認。メニュー再表示の実フォーカスは未観測。",
"0702":"実候補とイベント発火経路なし。識別ロジックの確認のみで、実ポインターとポータル未観測。",
"0703":"実候補でのアクセシビリティツリー未確認。aria-expanded指定値とフォーカス先を試験部品で確認。",
"0704":"実候補と理由画面の往復なし。復帰指示の有無は確認、表示時系列は未観測。",
"0303":"通知が閉じAの状態が消えBだけになった。ただしネイティブTab順は未観測。",
"0784":"3サイズの入力→親→描画命令は確認。実タブ移動後の復元は未観測。",
"1010":"イベントの振分けは確認したが、実画像の成否と各セルの見た目は未観測。",
"1021":"ブックマーク枝のテンプレートのみ。実名称・無効理由とアクセシビリティツリーは未観測。",
"1024":"既定履歴枝のテンプレートのみ。実名称・無効理由とアクセシビリティツリーは未観測。",
"1025":"無効イベントの起動0は確認。実ブラウザーのrole・理由・キーボード入力は未観測。",
}


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("input", type=Path)
    cli.add_argument("--out-name", default="auto22",
                     help="new evidence directory name under verify/")
    args = cli.parse_args()
    if not args.out_name.startswith("auto22") or not all(c.isascii() and (c.isalnum() or c in "-_") for c in args.out_name):
        raise SystemExit("invalid evidence directory name")
    out_dir = DIR.with_name(args.out_name)
    args.input = args.input.resolve(strict=True)
    if sha(args.input) != SOURCE_HASH:
        raise SystemExit("input SHA mismatch")
    ids = []
    with args.input.open(encoding="utf-8-sig", newline="") as f:
        for x in csv.DictReader(f):
            ids.append(x["ID"])
    expected = {"UC-"+n for n in list(SKIP)+list(LIMIT)+["0018"]}
    if len(ids) != 22 or set(ids) != expected or len(set(ids)) != 22:
        raise SystemExit("input ID mismatch")
    product_ui = subprocess.check_output(
        ["git","diff","--name-only",BASE,"--","src","packaging"],cwd=ROOT,text=True)
    if product_ui.strip():
        raise SystemExit("fixed source differs")
    out_dir.mkdir(exist_ok=False)
    rows = []
    with (out_dir/"run.jsonl").open("x", encoding="utf-8", newline="\n") as report:
        started = time.monotonic()
        for id in ids:
            n = id.removeprefix("UC-")
            t = time.monotonic()
            rec = {"id":id, "fixed":BASE, "input_sha256":SOURCE_HASH,
                   "observed_at":datetime.now().astimezone().isoformat(), "exit":None,
                   "observation":"", "detail":"", "seconds":None}
            if n in SKIP:
                rec.update(unit="未実施", verdict="未判定", detail=SKIP[n])
            elif t-started > 70:
                rec.update(unit="時間上限", verdict="未判定", detail="総時間上限70秒。未起動。")
            else:
                try:
                    run = subprocess.run([sys.executable,"-I","-B",str(TEST),id],cwd=ROOT,capture_output=True,
                                         timeout=6,text=True,encoding="utf-8",errors="replace")
                    rec.update(exit=run.returncode, seconds=round(time.monotonic()-t,3))
                    if run.returncode:
                        rec.update(unit="未判定（要原因判別）", verdict="未判定",
                                   detail=run.stderr.strip() or run.stdout.strip())
                    else:
                        rec["observation"]=json.loads(run.stdout)["observed"]
                        rec["unit"]="静的確認" if n in ("1021","1024") else "限定試験PASS"
                        rec["verdict"]="合格（隔離自動）" if n=="0018" else "未判定"
                        rec["detail"]=LIMIT.get(n,"隔離した制御のfocus・Escと伝播先を観測。実アプリ受入とは別。")
                except (subprocess.TimeoutExpired, ValueError) as exc:
                    rec.update(unit="実行不能", verdict="未判定", detail=str(exc),seconds=round(time.monotonic()-t,3))
            report.write(json.dumps(rec, ensure_ascii=False)+"\n")
            report.flush()
            rows.append([id,rec["verdict"],rec["unit"],rec["observation"],rec["detail"],f"run.jsonl:{len(rows)+1}",BASE])
    with (out_dir/"results.csv").open("x",encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ID","受入判定","限定試験","観測","独立条件・未判定理由","ログ行","固定SHA"])
        w.writerows(rows)
    with (out_dir/"results.csv").open(encoding="utf-8-sig", newline="") as f:
        rerun=list(csv.DictReader(f))
    assert [x["ID"] for x in rerun]==ids
    assert len((out_dir/"run.jsonl").read_text(encoding="utf-8").splitlines())==len(rerun)==22
    assert sha(args.input)==SOURCE_HASH
    print(json.dumps({"ids":len(rerun),"source":SOURCE_HASH,
                      "log":sha(out_dir/"run.jsonl"),"results":sha(out_dir/"results.csv"),
                      "statuses":{s:sum(x["受入判定"]==s for x in rerun) for s in set(x["受入判定"] for x in rerun)}
                      },ensure_ascii=True))


if __name__=="__main__":
    main()
