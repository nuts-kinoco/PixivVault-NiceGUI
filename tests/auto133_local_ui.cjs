// Standalone component contract test. No server, application, profile, artwork or network.
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const dir=path.join(__dirname,'../src/pixivvault_nicegui/ui');
const sources=['navigation','candidate_tags','global_shortcuts'];
function activate(name,ctx){
  assert(sources.includes(name));
  vm.runInNewContext(fs.readFileSync(path.join(dir,name+'.js'),'utf8'),ctx,{timeout:500});
}
class Signals{
 constructor(){this.listeners={}}
 addEventListener(k,fn){(this.listeners[k]??=[]).push(fn)}
 fire(k,e={}){for(const fn of this.listeners[k]??[])fn(e)}
}
function candidate(id){
 let doc=new Signals(),win={}, fonts=new Signals(), observers=0, observed=0;
 fonts.ready={then(){}};doc.fonts=fonts;doc.body=null;
 const label={},attrs={}, rowItems=[60,60].map(width=>({style:{},getBoundingClientRect:()=>({width})}));
 let choices=[{},{}],row={querySelectorAll:()=>rowItems};
 let menu={style:{},hidden:true,querySelectorAll:()=>choices,matches:()=>menu.showing,hidePopover(){this.showing=false},showPopover(){this.showing=true},contains:x=>choices.includes(x),offsetWidth:90,offsetHeight:60};
 let more={offsetWidth:20,querySelector:()=>label,getAttribute:s=>attrs[s],setAttribute:(s,v)=>attrs[s]=v,contains:x=>x===more,focus(){doc.activeElement=more},getBoundingClientRect:()=>({right:65,bottom:10})};
 let box={isConnected:true,clientWidth:200,contains:x=>x===more||choices.includes(x),getClientRects:()=>[{}],querySelector:s=>({'.pv-candidate-row':row,'.pv-candidate-menu':menu,'.pv-candidate-more':more})[s]};
 doc.querySelectorAll=s=>s==='.pv-candidates-box'?[box]:[];
 let recover=null;win.pvFocus={restore:opts=>recover=opts};
 class MO{observe(){observers++}};class RO{observe(){observed++}unobserve(){}};
 activate('candidate_tags',{window:win,document:doc,MutationObserver:MO,ResizeObserver:RO,getComputedStyle:n=>({columnGap:'0',visibility:n.style?.visibility||'visible'}),innerWidth:800,innerHeight:600});
 assert.equal(observers,0);doc.body={};doc.fire('DOMContentLoaded');assert.equal(observed,1);assert.equal(observers,1);assert.equal(more.hidden,true);assert.equal(attrs['aria-expanded'],'false');
 if(id==='UC-1009') return;
 box.clientWidth=90;doc.fonts.fire('loadingdone');assert.equal(more.hidden,false);assert.equal(label.textContent,'+1');assert.deepEqual(rowItems.map(x=>x.style.visibility),['','hidden']);assert.deepEqual(choices.map(x=>x.hidden),[true,false]);
 if(id==='UC-1006')return;
 doc.fire('click',{target:more});assert.equal(attrs['aria-expanded'],'true');assert.equal(menu.hidden,false);
 if(id==='UC-1007'){doc.fire('click',{target:{}});assert.equal(menu.hidden,true);assert.equal(attrs['aria-expanded'],'false');assert.equal(recover.origin,more);assert.equal(recover.excluded,menu);return;}
 let prevented=false,stopped=false;const ev={target:{closest:()=>box},key:'Escape',isComposing:true,preventDefault(){prevented=true},stopPropagation(){stopped=true}};
 doc.fire('keydown',ev);assert.equal(menu.hidden,false);ev.isComposing=false;doc.fire('keydown',ev);
 assert.equal(prevented,true);assert.equal(stopped,true);assert.equal(menu.hidden,true);assert.equal(doc.activeElement,more);
}
function navigation(id){
 const doc=new Signals(), media=new Signals(),win={},state={'aria-expanded':'true'},label={};let observed=0;
 const current={focus:()=>doc.activeElement=current};
 const toggle={getAttribute:k=>state[k],setAttribute:(k,v)=>state[k]=v,querySelector:()=>label,focus:()=>doc.activeElement=toggle};
 const region={querySelector:s=>s==='[data-testid=nav-toggle]'?toggle:current};doc.querySelector=()=>region;doc.querySelectorAll=()=>[];
 class MO{observe(){observed++}}
 activate('navigation',{document:doc,window:win,matchMedia:()=>media,MutationObserver:MO});
 assert.equal(observed,0);assert.equal(label.textContent,undefined);doc.body={};doc.fire('DOMContentLoaded');
 assert.equal(observed,1);assert.equal(label.textContent,'画面一覧を閉じる');assert.equal(state['aria-expanded'],'true');
 if(id==='UC-1038')return;
 media.matches=true;doc.activeElement={closest:s=>s==='.pv-nav'?region:null};media.fire('change');
 assert.equal(doc.activeElement,toggle);assert.equal(state['aria-expanded'],'false');assert.equal(label.textContent,'画面一覧を開く');
 media.matches=false;media.fire('change');assert.equal(doc.activeElement,current);
}
function shortcuts(id){
 const doc=new Signals(),win={};
 class El{constructor(){this.classList={contains:()=>false};this.isConnected=true;this.tagName='DIV'}getClientRects(){return [{}]}closest(){return null}matches(){return false}getAttribute(k){return k==='aria-hidden'?'false':null}contains(v){return v===this||v===this.control}querySelector(){return this.control}dispatchEvent(e){this.last=e}focus(){doc.activeElement=this}}
 class Key{constructor(type,opts){Object.assign(this,opts,{type})}}
 let viewer=new El(),learn=new El(),outer=new El(),previous=new El(),modal=null,waiting=null;viewer.control=previous;
 doc.querySelectorAll=s=>s==='[data-pv-viewer-shortcuts="true"]'?(viewer?[viewer]:[]):s.includes('pending')?(waiting?[waiting]:[]):s.includes('data-pv-learning')?[learn]:s.includes('.q-menu')&&modal?[modal]:[];
 activate('global_shortcuts',{document:doc,window:win,Element:El,HTMLElement:El,KeyboardEvent:Key,getComputedStyle:()=>({display:'block',visibility:'visible'})});
 if(id==='UC-1034'){doc.fire('focusin',{target:outer,relatedTarget:previous});assert.equal(doc.activeElement,previous);doc.activeElement=outer;doc.fire('focusin',{target:outer,relatedTarget:new El()});assert.equal(doc.activeElement,previous);outer.closest=()=>modal=new El();doc.activeElement=outer;doc.fire('focusin',{target:outer,relatedTarget:previous});assert.equal(doc.activeElement,outer);return;}
 const e=(key,extra={})=>({key,target:outer,preventDefault(){this.defaultPrevented=true},stopPropagation(){this.stopped=true},...extra});
 const v=e('ArrowRight');doc.fire('keydown',v);assert.equal(viewer.last.key,'ArrowRight');assert.equal(viewer.last.__pvGlobalForwarded,true);assert(v.defaultPrevented&&v.stopped);assert.equal(learn.last,undefined);
 viewer=null;const input=new El();input.tagName='INPUT';
 for(const x of [e('a',{isComposing:true}),e('a',{repeat:true}),e('a',{target:input}),e('a',{__pvGlobalForwarded:true})]){doc.fire('keydown',x);assert(!x.defaultPrevented);assert.equal(learn.last,undefined)}
 waiting=new El();const esc=e('Escape');doc.fire('keydown',esc);assert.equal(waiting.last.key,'Escape');const tab=e('Tab');doc.fire('keydown',tab);assert(tab.defaultPrevented);assert.equal(learn.last,undefined);
 waiting=null;let a=e('a');doc.fire('keydown',a);assert.equal(learn.last.key,'a');assert(a.defaultPrevented);
}
const cases={'UC-1006':candidate,'UC-1007':candidate,'UC-1008':candidate,'UC-1009':candidate,'UC-1034':shortcuts,'UC-1035':shortcuts,'UC-1038':navigation,'UC-1041':navigation};
const id=process.argv[2];assert(Object.hasOwn(cases,id));cases[id](id);console.log(id+' PASS '+cases[id].name);
