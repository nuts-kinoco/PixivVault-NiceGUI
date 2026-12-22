"use strict";
const assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const id = process.argv[2];
const input = JSON.parse(fs.readFileSync(0,"utf8"));
const BASE = path.join(__dirname, "../src/pixivvault_nicegui/ui/");
function fn(source, ctx) { return vm.runInNewContext("(" + source + ")", ctx, {timeout:500}); }
function component(file) {
  assert(["card_grid.js", "viewer_backup_grid.js"].includes(file));
  return vm.runInNewContext(fs.readFileSync(BASE + file,"utf8").replace("export default {","result = {") + "\nresult",
    {result:null, MutationObserver:class {}},{timeout:500});
}
function identify(message) { console.log(message); }
if (id === "UC-0018") {
  let visible = false, show = 0, hide = 0, parent = 0;
  const tip = {show(){show++;visible=true;},hide(){hide++;visible=false;},
    checkVisibility(){return visible;}};
  const context = {document:{querySelector:()=>null},getElement:()=>tip,getHtmlElement:()=>tip};
  fn(input[0],context)({target:{matches:name=>name===":focus-visible"}});
  assert(visible); assert.equal(show,1);
  for (const after of [0,1]) {
    const e={stopped:false,stopPropagation(){this.stopped=true;}};
    fn(input[1],context)(e);
    if (!e.stopped) parent++;
    assert.equal(parent,after);assert.equal(visible,false);
  }
  assert.equal(hide,1);
  identify("focus→ヒント表示。初回Escはヒントだけ閉鎖して伝播停止、次のEscは親に伝播（隔離イベント）。");
} else if (id === "UC-0011") {
  const origin = {role:"opener"}; const near = {role:"dialog"};
  const surface = {parentElement:{closest:()=>near}};
  const trace=[];
  const window={pvFocus:{originOf: node=>node===surface?origin:null,viewportVersion:()=>1,
    restore: info=>trace.push(info)}};
  fn(input,{window,document:{getElementById:()=>surface},emit:()=>trace.push("emit")})();
  assert.equal(trace.length,2);assert.equal(trace[0].origin,origin);
  assert.equal(trace[0].near,near);assert.equal(trace[0].excluded,surface);assert.equal(trace[1],"emit");
  identify("close側JS→起点復帰を指定して通知の閉鎖イベントを1回送達");
} else if (id === "UC-0200" || id === "UC-0201") {
  class El { focus(){document.activeElement=this;} closest(){return this;} contains(el){return this===el;} }
  const opener=new El(), menu=new El(), document={activeElement:opener,getElementById:()=>menu};
  const states=[];
  const window={pvFocus:{
    focusOnOpen: supplier=>{const surface=supplier();surface.focus();states.push(document.activeElement);},
    viewportVersion:()=>10, valid:v=>v===opener, resolveByKey:()=>null,
    restore: v=>{assert.equal(v.excluded,menu);v.origin.focus();states.push(document.activeElement);}
  }};
  const ctx={window,document,HTMLElement:El,WeakRef,requestAnimationFrame:cb=>cb()};
  fn(input["before-show"],ctx)();
  assert.equal(states[0],menu);assert.equal(menu.pvFocusOrigin,opener);
  if (id === "UC-0201") {
    fn(input.hide,ctx)();
    assert.equal(states[1],opener);assert.equal(window.pvMenuOrigin,null);
  }
  identify("共通メニューの開閉ハンドラのフォーカス指示を確認。旧失敗一覧や実DOMは未観測。");
} else if (id === "UC-0215") {
  const observed=[];
  const ctx={document:{getElementById:()=>({dataset:{failedSearchEpoch:"query",failedEpoch:"list"}})},
    emit:x=>observed.push(x)};
  fn(input[0],ctx)("表示名");fn(input[1],ctx)();
  console.log(JSON.stringify(observed));
} else if (id === "UC-0914" || id === "UC-0915") {
  const dialog={contains:()=>true};
  const focus={};
  const body={closest:()=>dialog,isConnected:true,getClientRects:()=>[1],scrollTop:29,querySelectorAll:()=>[]};
  const document={activeElement:focus,body:focus,getElementById:()=>body};
  const window={pvHistoryFocusClaims:new Set(["dialog","other"]),pvFocus:{focusVisible(){assert.fail("no history target");}}};
  const ctx={window,document};
  fn(input[0],ctx)();
  assert.equal(window.pvHistoryFocusClaims.has("dialog"),false);
  assert.equal(window.pvHistoryFocusClaims.has("other"),true);
  vm.runInNewContext(input[2],ctx,{timeout:500});
  assert.equal(body.scrollTop,11);
  if (id === "UC-0915") {
    body.scrollTop=40;
    fn(input[1],ctx)({isTrusted:false});
    assert(!window.pvHistoryFocusClaims.has("dialog"));
    fn(input[1],ctx)({isTrusted:true});
    assert(window.pvHistoryFocusClaims.has("dialog"));
    vm.runInNewContext(input[2],ctx,{timeout:500});
    assert.equal(body.scrollTop,40);
  }
  identify("再表示で自ダイアログだけの状態を解除。操作ありでスクロール位置を保持。実履歴・実入力は未観測。");
} else if (id === "UC-0696") {
  let visible=true; const opener={pvManagementEscape:{closing:true}};
  fn(input,{getElement:()=>({hide(){visible=false;}}),document:{getElementById:()=>opener}})();
  assert(!visible);assert(!Object.hasOwn(opener,"pvManagementEscape"));
  identify("管理メニューbefore-showでツールチップを閉鎖、前回Esc起点をクリア。");
} else if (["UC-0677","UC-0702","UC-0703","UC-0704"].includes(id)) {
  const attrs={}, menuItem={}; const restores=[];
  const btn={contains:()=>false,setAttribute:(k,v)=>attrs[k]=v};
  const card={}; let focusMoves=0, hides=0, reasonVisible=false;
  const popup={contains:x=>x===popup||x===menuItem,focus(){doc.activeElement=popup;focusMoves++}};
  const dialog={querySelector:()=>reasonVisible?{}:null};
  const doc={body:{},activeElement:btn,getElementById:s=>({button:btn,card,menu:popup,dialog})[s]};
  const ctx={document:doc,getElement:()=>({hide(){hides++;}}),window:{pvFocus:{restore:v=>restores.push(v.origin)}}};
  fn(input["before-show"],ctx)();
  assert.equal(btn.pvMenuOrigin,btn);
  doc.activeElement=doc.body;
  fn(input["show"],ctx)();
  assert.equal(doc.activeElement,popup);
  assert.equal(attrs["aria-expanded"],"true");
  if (id === "UC-0703") {
    doc.activeElement=menuItem;
    fn(input.show,ctx)();
    assert.equal(doc.activeElement,menuItem);assert.equal(focusMoves,1);
  }
  if (id === "UC-0702" || id === "UC-0677") {
    doc.activeElement=doc.body;
    fn(input["before-show"],ctx)();
    assert.equal(btn.pvMenuOrigin,card);assert.equal(hides,2);
    fn(input.show,ctx)();assert.equal(doc.activeElement,popup);
  }
  if (id === "UC-0704") {
    fn(input.hide,ctx)(); assert.equal(attrs["aria-expanded"],"false");assert.deepEqual(restores,[btn]);
    reasonVisible=true;fn(input.hide,ctx)();
    assert.equal(attrs["aria-expanded"],"false");assert.deepEqual(restores,[btn]);
  }
  identify("元のおすすめUIハンドラの呼出とフォーカス/ARIA命令の分岐を検証。実候補のポータルは未観測。");
} else if (id === "UC-1049") {
  const c=component("viewer_backup_grid.js");
  assert(c.template.includes("@load.capture") && c.template.includes("@error.capture"));
  const events=[[],[]], nodes=events.map(list=>({tagName:"IMG",classList:{add:v=>list.push(v)}}));
  c.methods.settle({target:nodes[0]},"loaded");
  c.methods.settle({target:nodes[1]},"failed");
  c.methods.settle({target:{tagName:"DIV"}},"loaded");
  assert.deepEqual(events,[["pv-native-thumb-loaded"],["pv-native-thumb-failed"]]);
  identify("load/error各画像のみ状態クラスを変更。デコード、画像描画は未観測。");
} else if (id === "UC-1010") {
  const c=component("card_grid.js"), traces=[[],[],[]], nodes=traces.map(()=>({}));
  assert(c.template.includes("@load.capture") && c.template.includes("@error.capture"));
  const thumbnails = new Map(nodes.map((key,i)=>[key,{settle:v=>traces[i].push(v)}]));
  for (const [i,value] of [[0,false],[1,true]]) c.methods.thumbnailSettled.call(
    {thumbnails},{target:{parentElement:nodes[i]}},value);
  assert.deepEqual(traces,[[false],[true],[]]);
  identify("成功/失敗イベントを対応する要素だけのsettleへ伝達。視覚状態・デコード未観測。");
} else if (id === "UC-1021" || id === "UC-1024") {
  const c=component("card_grid.js");
  const branch=id==="UC-1021"?c.template.split("layout === 'bookmark'")[1].split("layout === 'recommend'")[0]:
    c.template.match(/<template v-else>\s*<div v-for="\(card, index\) in cards"[\s\S]*?<\/template>\s*<div v-if="card\.actions/)[0] +
    c.template.slice(c.template.lastIndexOf('<div v-if="card.actions'),c.template.indexOf('pv-more-anchor'));
  assert(branch);
  assert(branch.includes(':aria-label="action.label"'));
  assert(branch.includes("action.disabled_reason || action.label"));
  identify("元の対象レイアウトの aria-label とツールチップの配線を静的確認。DOM・表示未観測。");
} else if (id === "UC-1025") {
  const c=component("card_grid.js");
  let prevented=0, sends=0, closes=0;
  const session={sequence:1,epoch:1};
  const state={layout:"local",grid_active:true,menuSession:session,render_epoch:1,
    menuEntryEnabled:c.methods.menuEntryEnabled,menuEntryState:c.methods.menuEntryState,
    send(){sends++;},hideMenu(){closes++;}};
  assert(c.template.includes('role="menuitem"') && c.template.includes(":data-disabled-reason"));
  c.methods.menuAction.call(state,{preventDefault(){prevented++;}},{key:"local",enabled:false},session);
  assert.equal(prevented,1);assert.equal(sends,0);assert.equal(closes,0);
  identify("無効項目のイベントで起動0。roleと理由文のテンプレート配線も確認。DOM未観測。");
} else {
  assert.fail("not an approved case");
}
