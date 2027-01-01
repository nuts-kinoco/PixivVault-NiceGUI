"""Evidence-only reconciliation for AUTOREST, without editing official ledgers."""
import ast,csv,hashlib,json,re,subprocess
from pathlib import Path
from collections import Counter
from datetime import datetime
HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
D=ROOT.parents[1]/'uc-scenarios-20261222'
def rows(p):
    with p.open(encoding='utf-8-sig',newline='') as h:return list(csv.DictReader(h))
def readcsv(f):return rows(D/f)
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def git(*args):return subprocess.check_output(['git','-C',str(ROOT),*args]).decode('utf-8').strip()
def write(f,arr):
    assert not (HERE/f).exists(), f
    with (HERE/f).open('w',encoding='utf-8-sig',newline='') as h:
        c=csv.DictWriter(h,fieldnames=list(arr[0]));c.writeheader();c.writerows(arr)
    assert rows(HERE/f)==arr
def blob_sha(sha1,path):return git('rev-parse',sha1+':'+path)
head=git('rev-parse','HEAD')
assert head=='e98d553fd8b3010276b5e199f3a1073a9cd6a20b'
srcfiles=['auto-results.csv','drop-review.csv','auto112-results.csv','OPEN-ROWS.csv','scenarios.csv','auto112-evidence-9fae1409/coverage.csv','auto112-evidence-9fae1409/local.jsonl','auto112-evidence-9fae1409/REPORT.md']
hashes={f:sha(D/f) for f in srcfiles}
raw=readcsv('auto-results.csv'); dr=readcsv('drop-review.csv')
ar=[x for x in raw if x['判定']=='未判定']; dd=[x for x in dr if x['独立判定']=='未判定']
assert (len(raw),len(dr),len(ar),len(dd))==(133,122,112,48)
assert len(set(x['ID'] for x in ar+dd))==160
by=lambda L:{x['ID']:x for x in L}
prior=by(readcsv('auto112-results.csv')); cov=by(readcsv('auto112-evidence-9fae1409/coverage.csv'));spec=by(readcsv('OPEN-ROWS.csv')); sc={x['SID']:x for x in readcsv('scenarios.csv')}
hist={x['id']:x for x in (json.loads(l) for l in (D/'auto112-evidence-9fae1409/local.jsonl').read_text('utf-8').splitlines())}
assert set(prior)==set(x['ID'] for x in ar)
JP='src/pixivvault_nicegui/'
old='9fae140997d1e25b8c523be3ae6f583a34f56306'
paths={'failed':['ui/failed_records_view.py','failed_records_state.py'],'native':['native_lifecycle.py'],'zoom':['ui/artwork_viewer.py']}
for v in paths.values():
    for f in v:assert blob_sha(old,JP+f)==blob_sha(head,JP+f)
def fnbody(text):return next(ast.dump(n,include_attributes=False) for n in ast.walk(ast.parse(text)) if isinstance(n,ast.FunctionDef) and n.name=='_build_db_banner')
assert fnbody(git('show',old+':'+JP+'ui/shell.py'))==fnbody((ROOT/JP/'ui/shell.py').read_text('utf-8'))
probes={}
for f in ['widget-result.txt','author-result.txt']:
 q=json.loads((HERE/f).read_text('utf-8-sig'))
 assert not q['blocked_hosts'] and q['port']!=8097
 for i,res in q['results'].items():
    assert res=='PASS'
    probes[i]=(f,q['observed'][i])
assert (HERE/'uc0701-log.txt').read_text('utf-8-sig').count(' ... ok')==8
probes['UC-0701']=('uc0701-log.txt; tests/test_uc0701_card_image.py','候補J既存の部品を実Chromiumで再実行。実画像URL・作品なし。画像だけdragstart抑止、親・クリック・キー動作、5レイアウト共通を計8項目確認。')
def row(i,src,scope,oldstate,state,kind,why,ev,other=''):
 return {'ID':i,'原票':src,'要素':spec[i]['要素'],'判定対象':scope,'原票状態':oldstate,'結果':state,'区分':kind,'根拠と不足':why,'証拠':ev,'補記':other,'候補J':head}
auto=[];drop=[]
for x in ar:
 i=x['ID'];y=prior[i];scope='自動試験契約（実機・配備受入ではない）'
 if i in probes:
    f,msg=probes[i];res='合格';kind='候補J実行（既存UC0701試験の再実行）' if i=='UC-0701' else '候補J実行（追加UI試験）';ev=f;reason=msg
 elif y['判定']=='合格':
    assert hist[i]['exit']==0 and not hist[i]['diagnostic_only']
    k=int(i[-4:]); group='native' if k in [3,4,5] else 'zoom' if k>1000 else 'banner' if k==757 else 'failed'
    equiv='候補Jで対象メソッドAST一致' if group=='banner' else '候補Jで対象ファイルのgit blob一致: '+','.join(paths[group])
    res='合格';kind='既存限定試験の再利用';reason=y['理由']+' '+equiv;ev='auto112-results.csv:'+i+'; auto112-evidence-9fae1409/local.jsonl:'+i
 else:
    res='判定不能';kind=y['分類'];reason=y['理由'];ev='auto112-results.csv:'+i+'; auto112-evidence-9fae1409/coverage.csv:'+i
    if i in ['UC-0210','UC-0211','UC-0209','UC-0212','UC-0203']:reason+=' 候補Jの現在の無作品・空一覧では対象行と有効な削除起点を得られず、メニュー単体やテスト専用の偽起点の結果を流用しない。'
    if kind.startswith('対象外'):reason+=' 今回は原票の理由分類のみ。経路へアクセス・試行なし。'
 auto.append(row(i,'auto-results.csv',scope,x['判定'],res,kind,reason,ev))
# DROP assesses substitute coverage, not product acceptance. A provable missing dimension
# rejects the proposed consolidation, but alone cannot prove the product works or fails.
mismatch={
'UC-0288':('ui/job_views.py:429-439','候補Jでは当該ループに失敗CSV、クリア、再試行の3配線。代表S13のキュー順序変更とは機能が一致しない。'),
'UC-0768':('ui/shell.py:247-252','条件付きでRankingViewとGalleryViewは相互排他的。代表S37はランキング画面で操作するためGalleryView枝の入力を観測できない。'),
'UC-0785':('ui/shell.py:1155-1177','設定先のコールバックは共通だが、当行の起点は統合画面の従来画面（legacy_factory）内。代表S01には従来画面を開く操作がない。'),
'UC-0787':('ui/shell.py:1155-1177','単独MediaDownloadViewは統合画面を通る場合と別のelif枝。S01の統合DL上の設定ボタンはこの起点を通らない。'),
'UC-0408':('ui/library_view.py:BookmarkView、scenarios.csv:S35','BookmarkViewの作者を開く配線は、S35にある更新・作品閲覧・複数選択・DLだけでは観測されない。作者を開く明示の手順・合格条件がない。'),
'UC-0410':('ui/library_view.py:BookmarkView、scenarios.csv:S34','当行はブックマーク起点の類似検索で、代表S34はライブラリ起点。代表手順で当行と同じ入口は実行されない。'),
'UC-0694':('ui/recommend_view.py:RecommendationViewer、scenarios.csv:S47','ビューア内の作者遷移を対象とする行に対し、代表S47の起点はおすすめの一覧カードメニュー。入口が別。'),
'UC-0695':('ui/recommend_view.py:933-939、scenarios.csv:S45','候補Jのon_select_workは表示中ビューアの選択でnavigating=Trueを渡す。S45の棚のクリックとビューア開閉は開いた後の別作品選択を含まない。'),
}
for x in dd:
 i=x['ID'];reason=x['独立判定の根拠'];ev='drop-review.csv:'+i+'; drop.csv:'+i
 if i in mismatch:
    p,msg=mismatch[i];state='不合格';kind='除外提案を不採用（行を残す）';reason=msg;ev+='; 候補J '+p+'; scenarios.csv:'+x['元の代表IDまたはSID']
 else:
    state='判定不能';kind='除外同等性が未証明・行を残す'
    if '借用・認証・保護' in reason:kind='借用・認証・保護は分類のみ'
    reason+=' '+x['戻し先・代表の条件（提案、実施結果ではない）']+'。この行の運用条件は実行していない。'
 drop.append(row(i,'drop-review.csv','除外提案と代表の同等性（製品機能合否ではない）',x['独立判定'],state,kind,reason,ev,'製品機能は判定不能。除外の自動確定・正本への反映なし。'))
write('auto-rest.csv',auto);write('drop-rest.csv',drop)
assert {f:sha(D/f) for f in srcfiles}==hashes
a=Counter(x['結果'] for x in auto);b=Counter(x['結果'] for x in drop)
s=dict(start_jst='2026-12-23T12:31:01+09:00',finished_jst=datetime.now().astimezone().isoformat(),base=head,source=str(D),source_sha256=hashes,scope=[len(auto),len(drop)],input_other=dict(auto_pass=21,drop_previously_valid=38,drop_previously_restore=36),auto=dict(a),drop_proposal_only=dict(b),auto_by_evidence=dict(Counter(x['区分'] for x in auto)),drop_by_reason=dict(Counter(x['区分'] for x in drop)),output_sha256={f:sha(HERE/f) for f in ['auto-rest.csv','drop-rest.csv','widget-result.txt','author-result.txt','uc0701-log.txt']})
print(json.dumps(s,ensure_ascii=False,indent=2))
