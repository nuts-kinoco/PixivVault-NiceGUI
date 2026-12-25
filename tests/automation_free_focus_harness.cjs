/* Inert DOM tokens running the product focus recovery and emitted RAFs, no browser. */
const fs = require('node:fs');
const vm = require('node:vm');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
let doc; const events=[];
class Item {
  constructor(id, p, x) {
    this.id=id; this.parentElement=p; this.x=x; this.dataset={};
    this.isConnected=true; this.tabIndex=0; this.attrs={};
  }
  contains(node) {
    for(let n=node;n;n=n.parentElement) if(n===this)return true;
    return false;
  }
  matches(selector){return selector === ":disabled" && this.disabled === true;}
  closest(selector) {
    if (!selector.includes('[aria-hidden')) return null;
    for(let n=this;n;n=n.parentElement) if(n.attrs['aria-hidden']==='true')return n;
    return null;
  }
  querySelectorAll(){return [];}
  hasAttribute(name){return Object.hasOwn(this.attrs,name);}
  getAttribute(name){return this.attrs[name]??null;}
  checkVisibility(){return true;}
  getBoundingClientRect(){return {left:this.x,top:0,width:4,height:4};}
  focus(){doc.activeElement=this;}
  dispatchEvent(event){events.push([this.id,event.type]);}
}
const body=new Item('body',null,0), viewer=new Item('viewer',body,10);
const close=new Item('viewer-close',viewer,20);
const generic=new Item('generic-opener',body,30);
const tour=new Item('library-new-unread-tour',body,40);
tour.disabled=Boolean(data.tourDisabled);
if(data.observeFocus) tour.attrs['data-pv-return-probe']='';
const other=new Item('other-control',body,50);
const all=[body,viewer,close,generic,tour,other];
viewer.attrs['aria-hidden']='true'; viewer.pvFocusOrigin=generic;
doc={body,documentElement:body,activeElement:data.claimed?other:close,
     addEventListener(){},querySelectorAll(){return [];},querySelector(){return null;},hasFocus(){return true;},
     elementsFromPoint(x){return [all.find(item=>item.x+2===x)].filter(Boolean);},
     getElementById(id){return all.find(item=>item.id===id)??null;}};
const pending=[];
const context=vm.createContext({document:doc,HTMLElement:Item,
  window:{addEventListener(){}},MutationObserver:class {observe(){}},
  requestAnimationFrame:cb=>pending.push(cb), WeakRef, Event});
vm.runInContext(fs.readFileSync(process.argv[2],'utf8'),context);
for(const script of data.scripts)vm.runInContext(script,context);
while(pending.length)pending.shift()();
console.log(JSON.stringify({focus:doc.activeElement.id,...(data.observeFocus?{events}: {})}));