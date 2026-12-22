"""Exercise only pre-audited local UI handlers. No PV imports, services or media."""
import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS, MethodType

ROOT=Path(__file__).resolve().parents[1] / "src/pixivvault_nicegui/ui"
def parse(name):
    return ast.parse((ROOT/(name+".py")).read_text(encoding="utf-8"))
def method(tree,name):
    hit,=[n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name==name]
    return hit
def compiled(tree,name,env):
    item=method(tree,name)
    module=ast.Module(body=[item],type_ignores=[])
    exec(compile(module,"isolated_UI_method","exec"),env)
    return env[name]
def template(node,markers):
    if isinstance(node,ast.Constant):
        return node.value
    assert isinstance(node,ast.JoinedStr)
    return "".join(v.value if isinstance(v,ast.Constant) else markers[ast.unparse(v.value)] for v in node.values)
def on(tree, event, fromnode=None):
    return [x for x in ast.walk(tree) if isinstance(x,ast.Call) and isinstance(x.func,ast.Attribute) and x.func.attr=='on' and x.args and isinstance(x.args[0],ast.Constant) and x.args[0].value==event and (not fromnode or ast.unparse(x.func.value)==fromnode)]
def js_handler(item,markers):
    return template(next(k.value for k in item.keywords if k.arg=='js_handler'),markers)
def node(id, source, payload=None):
    result=subprocess.run(["node",str(Path(__file__).with_name("auto133_event_adapter.cjs")),id],input=json.dumps([source,payload]),text=True,encoding="utf-8",capture_output=True,timeout=4,check=True)
    return json.loads(result.stdout)
def check(id):
    if id=="UC-1028":
        source=(ROOT/'focus_recovery.js').read_text(encoding='utf8')
        assert node(id,source)==[0,0,1,2]
    elif id in ("UC-1063","UC-1064"):
        t=parse('learning_view')
        hits=[x for x in ast.walk(t) if isinstance(x,ast.JoinedStr) and any(isinstance(e,ast.Constant) and "root.__pvSummaryResize" in str(e.value) and "stageObserver.disconnect()" in str(e.value) for e in x.values)]
        source=template(hits[0],{"self.root.html_id":"blank-root","self.picture.html_id":"unused-empty-element"})
        assert len(hits)==1
        assert node(id,source) is True
    elif id=="UC-0895":
        item,=on(parse("unified_download_view"),"keydown.escape","row")
        assert node(id,js_handler(item,{"name_tip.id":"71"}))==[[71,"hide",[]]]
    elif id=="UC-0880":
        t=parse("unified_download_view")
        item,=[x for x in on(t,"resize") if "q-resize-observer" in ast.unparse(x.func.value)]
        assert ast.unparse(item.args[1])=="lambda e: self.on_body_size(e.args)"
        vals=node(id,js_handler(item,{"self.root.html_id":"root"}))
        assert vals==[239,240,241,1]
        env={}
        for x in t.body:
            if isinstance(x,ast.Assign) and ast.unparse(x.targets[0]) in ("BODY_MIN_H","(BAND_CLOSED_H, BAND_OPEN_H)"):
                exec(compile(ast.Module(body=[x],type_ignores=[]),"component constants","exec"),env)
        on_size=compiled(t,'on_body_size',env);set_open=compiled(t,'_set_band_open',env)
        class E:
            def __init__(self): self.props={}
            def update(self): pass
            def style(self,**kwargs): self.css=kwargs
            def set_visibility(self,v): self.visible=v
            def set_text(self,v): self.text=v
        for h in vals:
            s=NS(band_open=True,body_h=300,band_height=140,band=E(),hint_row=E(),sumband=E(),hint_caret=E(),hint_text=E(),render_band_boxes=lambda:None,_render_band=lambda:None)
            s._set_band_open=MethodType(set_open,s);on_size(s,h)
            assert s.band_open==(h>=240)
            if h<240:
                assert s.hint_row.props['aria-expanded']=='false' and s.band_height==84 and s.sumband.visible is False
    elif id=="UC-0116":
        tree=parse("deferred_slot");env={}
        events=[]
        slot=NS(props={});slot.mount=MethodType(compiled(tree,'mount',env),slot)
        handler=compiled(tree,'mount_when_expanded',env)
        assert handler(slot,NS(on_value_change=events.append)) is slot and len(events)==1
        values=[]
        for value in [False,True,False,True]:
            events[0](NS(value=value));values.append(bool(slot.props.get('active')))
        assert values==[False,True,True,True]
        assert node(id,(ROOT/'deferred_slot.js').read_text(encoding='utf8'),values)==[None,"blank-controls","blank-controls","blank-controls"]
    else: raise ValueError(id)
if __name__=="__main__":
    check(sys.argv[1]);print(sys.argv[1]+" PASS local real event handler")
