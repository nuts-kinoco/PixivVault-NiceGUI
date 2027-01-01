// Isolated DOM adapter: only blank layout and event objects; no browser, fetch or service.
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const [source,payload]=JSON.parse(fs.readFileSync(0,'utf8')),id=process.argv[2];
const run=(s,env)=>vm.runInNewContext(s,env,{timeout:500});
class Signals{constructor(){this.l={}}addEventListener(k,f){this.l[k]=f}removeEventListener(k,f){if(this.l[k]===f)delete this.l[k]}fire(k,e={}){this.l[k]?.(e)}}
function main(){
 if(['UC-0101','UC-0102','UC-0103'].includes(id)){
  const label={open:id!=='UC-0101',showPopover(){this.open=true},hidePopover(){this.open=false},matches(){return this.open}};
  const title={textContent:'label',scrollWidth:100,clientWidth:55};let focus=true,stops=0;
  const e={target:{matches:()=>focus,closest:()=>({querySelector:()=>title})},stopPropagation(){stops++}};
  const h=run('('+source+')',{document:{getElementById:k=>k==='plain-label'?label:null}});
  h(e);if(id==='UC-0101'){assert.equal(label.open,true);assert.equal(label.textContent,title.textContent);label.open=false;focus=false;h(e);assert.equal(label.open,false);focus=true;title.clientWidth=120;h(e);assert.equal(label.open,false)}else{assert.equal(label.open,false);if(id==='UC-0103'){assert.equal(stops,1);h(e);assert.equal(stops,1)}}return true
 }
 if(id==='UC-0343'||id==='UC-0344'){
  let got;const args={width:1800,height:800,viewport:142,aspect:1};const el={closest:()=>({getBoundingClientRect:()=>({top:88.1})})};
  const h=run('('+source+')',{window:{innerWidth:1620,innerHeight:800},emit:v=>got=v});
  h({currentTarget:{querySelector:()=>el},detail:args});return got
 }
 if(id==='UC-1043'||id==='UC-1044'){
  const doc=new Signals(),media=new Signals();let count=0,stops=0;const ring={isConnected:true,checkVisibility:()=>true,animate(){count++;return {cancel(){stops++},effect:{updateTiming(){}}}}};
  class ResizeObserver{observe(){}disconnect(){}}
  media.matches=false;doc.hidden=false;
  const c=run('('+source+')',{document:doc,window:{matchMedia:()=>media},ResizeObserver});let ctx={$refs:{ring}};c.mounted.call(ctx);assert.equal(count,1);
  const reduced=id==='UC-1043',signal=reduced?media:doc,prop=reduced?'matches':'hidden',event=reduced?'change':'visibilitychange';
  signal[prop]=true;signal.fire(event);assert.equal(stops,1);assert.equal(ctx.ringAnimation,null);signal[prop]=false;signal.fire(event);assert.equal(count,2);
  c.beforeUnmount.call(ctx);signal.fire(event);assert.equal(count,2);assert.equal(stops,2);return true
 }

 if(id==='UC-0895'){let calls=[];run('('+source+')()',{runMethod:(...args)=>calls.push(args)});return calls}
 if(id==='UC-0880'){
  return [279,280,281,24].map(clientHeight=>{
   let got;run('('+source+')()',{document:{getElementById:()=>({clientHeight,querySelector:s=>({offsetHeight:s==='.pv-ud-header'?20:10})})},getComputedStyle:()=>({rowGap:'5px'}),emit:v=>{got=v}});return got})
 }
 if(id==='UC-0116'){
  assert(source.startsWith('export default '));const component=run('('+source.replace(/^export default /,'').trim().replace(/;$/,'')+')',{});
  return payload.map(active=>{let calls=0;const value=component.render.call({active,$slots:{default:()=>{calls++;return 'blank-controls'}}});assert.equal(calls,active?1:0);return value})
 }
 if(id==='UC-1028'){
  const document=new Signals(),window=new Signals();class MutationObserver{observe(){}};
  run(source,{document,window,MutationObserver});
  let res=[window.pvFocus.viewportVersion()];for(const [type,trusted] of [['wheel',false],['wheel',true],['touchmove',true]]){document.fire(type,{isTrusted:trusted});res.push(window.pvFocus.viewportVersion())}
  return res
 }
 const window=new Signals(),root=new Signals(), triggered=[], observed=[],disconnect=[];
 root.isConnected=true;root.getAttribute=k=>({'data-summary-open':'true','data-active':'true','data-review-open':'false'})[k];let h=480;
 const viewport={getBoundingClientRect:()=>({height:h-25}),style:{removeProperty(){}}};
 root.querySelector=s=>s==='.pv-trend-viewport'?viewport:null;
 root.getBoundingClientRect=()=>({width:700,height:h});
 class CustomEvent{constructor(type,o){this.type=type;this.detail=o?.detail}}
 root.dispatchEvent=e=>{triggered.push(e);root.fire(e.type,e)};
 class ResizeObserver{observe(o){observed.push(o)}disconnect(){disconnect.push('size')}}
 class MutationObserver{observe(){}disconnect(){disconnect.push('tree')}}
 run(source,{window,document:{getElementById:k=>k==='blank-root'?root:null},CustomEvent,ResizeObserver,MutationObserver,requestAnimationFrame:fn=>fn()});
 assert(observed.includes(root)&&observed.includes(viewport));assert.equal(triggered.length,2);
 if(id==='UC-1063'){h=560;window.fire('resize');assert.deepEqual(triggered.slice(-2).map(e=>e.type),['summary-resize','trend-measure']);assert.equal(triggered.at(-1).detail.height,560);assert.equal(triggered.at(-1).detail.viewport,535);return true}
 assert.equal(id,'UC-1064');root.fire('summary-dispose');assert.deepEqual(disconnect,['size','tree']);assert.equal(root.__pvSummaryResize,undefined);window.fire('resize');assert.equal(triggered.length,2);return true
}
console.log(JSON.stringify(main()));
