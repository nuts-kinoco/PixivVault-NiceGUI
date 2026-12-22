// Execute only the existing isolated geometry/event script. Blank element, no asset.
'use strict';
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const id=process.argv[2],script=fs.readFileSync(0,'utf8');
class Signals {
  constructor(){this.listeners={};this.dataset={};this.clientWidth=250}
  addEventListener(type,fn){(this.listeners[type]??=[]).push(fn)}
  fire(type,e){for(const fn of this.listeners[type]??[])fn(e)}
  getBoundingClientRect(){return {width:250,height:250,left:0,top:0}}
}
const viewport=new Signals(),viewer=new Signals(), label={},blankGeometry={complete:true,naturalWidth:500,naturalHeight:500,closest:()=>null};
const plane={style:{},querySelector:()=>blankGeometry},buttons=new Map();
viewport.querySelector=()=>plane;
viewer.dataset={zoomGeneration:'empty',zoomReady:'true'};
viewer.getAttribute=()=> 'false';
viewer.querySelector=sel=> {
 if(sel.includes('zoom-viewport'))return viewport;
 if(sel.includes('zoom-plane'))return plane;
 if(sel.includes('zoom-value'))return label;
 if(!buttons.has(sel))buttons.set(sel,new Signals());return buttons.get(sel);
};
let capture=null;
viewport.setPointerCapture=x=>capture=x;
viewport.hasPointerCapture=x=>capture===x;
viewport.releasePointerCapture=x=>{assert.equal(x,capture);capture=null};
class Observer{observe(){} disconnect(){}}
vm.runInNewContext(script,{document:{getElementById:key=>key==='blank-zoom'?viewer:null},ResizeObserver:Observer,MutationObserver:Observer,clearTimeout(){},setTimeout(){}},{timeout:500});
const e=(extras={})=>({pointerId:2,button:0,clientX:125,clientY:125,target:{closest:()=>null},preventDefault(){this.prevented=true},stopImmediatePropagation(){this.stopped=true},...extras});
assert.equal(viewport.dataset.zoomScale,'1');
viewer.querySelector('[data-testid="viewer-zoom-in"]').fire('click',e());
assert.equal(viewport.dataset.zoomScale,'1.25');
if(id==='UC-1054'){
 const noPan=e();viewport.fire('dragstart',noPan);assert(!noPan.prevented);
 viewport.fire('pointerdown',e());const pan=e();viewport.fire('dragstart',pan);assert(pan.prevented);
}else{
 viewport.fire('pointerdown',e());const moving=e({clientX:145});viewport.fire('pointermove',moving);assert(moving.prevented);
 assert.equal(capture,2);assert.equal(viewport.dataset.dragging,'true');assert.equal(viewport.dataset.zoomX,'20');
 if(id==='UC-1056'){
  viewport.fire('pointercancel',e({pointerId:1}));assert.equal(capture,2);
  viewport.fire('pointercancel',e());assert.equal(capture,null);assert.equal(viewport.dataset.dragging,'false');
  const after=e({clientX:150});viewport.fire('pointermove',after);assert.equal(viewport.dataset.zoomX,'20');assert(!after.prevented);
 }else{
  assert.equal(id,'UC-1058');viewport.fire('pointerup',e());
  const first=e(),second=e();viewport.fire('click',first);viewport.fire('click',second);
  assert(first.prevented&&first.stopped);assert(!second.prevented&&!second.stopped);
 }
}
console.log(id+' PASS zoom controls');
