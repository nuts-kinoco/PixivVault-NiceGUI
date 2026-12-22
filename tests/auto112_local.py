"""Explicit PV-AUTO112 only; compile reviewed UI subsets, no product imports."""
import ast
from builtins import id as object_id
import csv
import csv as std_csv
import io
import sys
import types
from collections import Counter
from pathlib import Path, PureWindowsPath
from threading import RLock

ROOT=Path(__file__).resolve().parents[1]/'src'/'pixivvault_nicegui'
def tree(path):return ast.parse((ROOT/path).read_text(encoding='utf8'))
def selector(tree,name,owner=None):
    if owner:tree=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name==owner)
    hit,=[x for x in tree.body if isinstance(x,(ast.FunctionDef,ast.AsyncFunctionDef)) and x.name==name]
    return hit
def install(body,label,ns):
    exec(compile(ast.Module(body=body,type_ignores=[]),label,'exec'),ns)
def get(tree,name,ns,owner=None):
    install([selector(tree,name,owner)],'local UI handler',ns);return ns[name]
N=types.SimpleNamespace
class El:
    def __init__(self,label='',fn=None,parent=None):
        self.label=label;self.on_click(fn);self.parent=parent;self.props=self;self.attributes={};self.html_id='label-'+str(object_id(self));self.deleted=False
    def __enter__(self):return self
    def __exit__(self,*_):return False
    def __setitem__(self,k,v):self.attributes[k]=v
    def props(self,*_):return self
    def __call__(self,s=''):
        for key in s.split():
            if '=' in key:
                k,v=key.split('=',1);self.attributes[k.strip("'")]=v.strip("'")
        return self
    def classes(self,*args,**kwargs):return self
    def set_text(self,text):self.label=text
    def set_enabled(self,value):self.enabled=bool(value)
    def set_visibility(self,value):self.visible=bool(value)
    def set_value(self,value):self.value=value
    def on_click(self,fn):self.callback=fn
    def on(self,event,fn,**kwargs):self.receive=fn;self.js=kwargs['js_handler']
    def update(self,*args):self.updated=args
    def open(self):self.opened=True
    def close(self):self.opened=False
def failed(id):
    p=tree('failed_records_state.py')
    # Imports are standard library only.
    assert all(n.module in {'__future__','dataclasses','io','itertools','typing'} for n in p.body if isinstance(n,ast.ImportFrom))
    assert all(a.name=='csv' for n in p.body if isinstance(n,ast.Import) for a in n.names)
    mod=types.ModuleType('local_failed_records_state');sys.modules[mod.__name__]=mod
    exec(compile(p,'local failed-record state','exec'),mod.__dict__)
    # Opaque UI row keys outside the product's artwork-ID syntax. No artwork, URLs, or files.
    codes=['Timeout','404','Forbidden','No space','unsupported','miscellaneous']
    rows=[mod.FailureRecord('row-'+str(i),'','','',codes[i%6],'',0) for i in range(12)]
    t=tree('ui/failed_records_view.py')
    env={'Counter':Counter,'PAGE_SIZE':mod.PAGE_SIZE,'csv_bytes':mod.csv_bytes}
    owner='FailedRecordsView'
    init=selector(t,'__init__',owner)
    def wired(target, expr):
        xs=[ast.unparse(n) for n in ast.walk(init) if isinstance(n,ast.Call) and ast.unparse(n.func)=='self._wire']
        assert any(target in src and expr in src for src in xs)
    controls='root counter pages reload_button search_input clear_all_item clear_all_label retry_all _retry_unaccepted_tip cancel_retry_button retry_exclusions export_label export_item status alert empty recovery clear_search clear_category'.split()
    v=N(**{k:El() for k in controls})
    v.services=N(failed_records_available=True);v._loaded=True;v.active=True;v.closed=False;v._retry_busy=False;v._remove_busy=False
    v._managed_failure_count=None;v._failure_snapshot=None;v._has_retained_exports=False;v._visible_row_signature=None
    v._epoch='local-control-generation';v._search_epoch='local-input-generation'
    v.category_buttons={k:El() for k in ['all',*(x[0] for x in mod.CATEGORIES)]}
    v.category_counts={k:El() for k in v.category_buttons}
    v.state=mod.FailedRecordsState(rows);v._retry_supported=lambda row:True;v._refresh_retry_states=lambda:None
    v._render_rows=lambda rows,*args:setattr(v,'visible_rows',rows);v._invalidate=lambda **kwargs:None
    for name in ('_allowed','render','_wire','search','select_category','change_page','export'):
        setattr(v,name,types.MethodType(get(t,name,env,owner),v))
    def fire(el,cb,category=False,add=None):
        v._wire(el,'update:model-value' if add is not None else 'click',cb,value=add is not None)
        payload={'epoch':v._search_epoch if add is not None else v._epoch}
        if add is not None:payload['value']=add
        el.receive(N(args=payload))
    v.render()
    assert v.counter.label=='12 / 12 件'
    if id=='UC-0188':
        import asyncio
        wired('self.reload_button','self.request_refresh')
        v.client=El();v._read_revision=0;v._pending_remove_focus=None;v._on_refreshed=None
        v._refresh=types.MethodType(get(t,'_refresh',env,owner),v)
        v.request_refresh=types.MethodType(get(t,'request_refresh',env,owner),v)
        tasks=[];env['background_tasks']=N(create=tasks.append)
        async def local_rows(): return rows[2:4]
        async def unusable_rows(): raise OSError('offline local reader rejected')
        v.services.read_failed_records=local_rows
        fire(v.reload_button,v.request_refresh)
        assert v.state.loading and v.status.label=='読み込み中です' and not v.reload_button.enabled
        asyncio.run(tasks.pop());assert v.counter.label=='2 / 2 件' and v._read_revision==1 and not v.alert.visible
        v.services.read_failed_records=unusable_rows
        fire(v.reload_button,v.request_refresh)
        asyncio.run(tasks.pop());assert v.counter.label=='2 / 2 件' and v.alert.visible and v._read_revision==1
    elif id=='UC-0189':
        wired('self.search_input','self.search')
        fire(v.search_input,v.search,add='  row-10 ')
        assert v.search_input.value=='  row-10 ' and v.visible_rows==(rows[10],) and v.counter.label=='1 / 12 件'
        v.search_input.receive(N(args={'epoch':'stale','value':'row-0'}));assert v.visible_rows==(rows[10],)
    elif id in ('UC-0206','UC-0207'):
        direction=-1 if id=='UC-0206' else 1
        wired('self.pages.previous' if direction<0 else 'self.pages.next','self.change_page('+str(direction)+')')
        if direction<0:assert v.state.set_page(1);v.render()
        fire(El(),lambda:v.change_page(direction))
        assert v.pages.updated==(1,2) if direction<0 else v.pages.updated==(2,2)
        assert v.visible_rows==(tuple(rows[:8]) if direction<0 else tuple(rows[8:]))
        assert v.counter.label=='12 / 12 件'
    elif id=='UC-0202':
        wired('self.export_item','self.export')
        got=[];v.client=El();v.export_item.menu=El();v.export_item.menu.open()
        env['ui']=N(download=N(content=lambda *args:got.append(args)))
        v.state.set_page(1);v.render()
        fire(v.export_item,v.export)
        data,name,mime=got[0];parsed=list(std_csv.DictReader(io.StringIO(data.decode('utf-8-sig'))))
        assert [r['work_id'] for r in parsed]==[x.work_id for x in rows] and name=='failed_queue_export.csv'
        assert mime.startswith('text/csv') and '12 件' in v.status.label and not v.export_item.menu.opened
    else:
        key={'0190':'all','0191':'communication','0192':'not_found','0193':'permission_age','0194':'save_dest','0195':'format','0196':'other'}[id[-4:]]
        if key=='all':v.select_category('other')
        wired('button','self.select_category(value)')
        fire(v.category_buttons[key],lambda:v.select_category(key))
        expected=tuple(rows) if key=='all' else tuple(x for x in rows if mod.classify_reason(x.error_reason)==key)
        assert v.visible_rows==expected[:8] and v.counter.label==f'{len(expected)} / 12 件'
        assert v.category_buttons[key].attributes['aria-pressed']=='true'
        assert v.category_counts['all'].label=='12'

def native(id):
    t=tree('native_lifecycle.py'); owner='NativeTrayBridge';events=[];env={}
    init=selector(t,'__init__',owner)
    env.update(_tray_event=lambda event:events.append(event),_tray_failure=lambda step,error:events.append(step))
    env['release_owned_tray_exit']=lambda *args:events.append('release-owned')
    controller=N(start=lambda:events.append('start'),minimize=lambda:events.append('minimize'),complete_close=lambda:events.append('tray-close'),icon=object())
    s=N(_exit_lock=RLock(),_native_closed=False,failed=False,closed=False,controller=controller,
        _exit_token='blank-token',app=N(native=N()),_sender=N(close=lambda:events.append('send-close')),_receiver=N(close=lambda:events.append('receive-close')))
    for name in ('shown','minimized','_on_closed','close'):
        setattr(s,name,types.MethodType(get(t,name,env,owner),s))
    listeners={}
    s.app.native.on=lambda event,fn:listeners.__setitem__(event,fn)
    bound=[n for n in init.body if isinstance(n,ast.Expr) and isinstance(n.value,ast.Call) and ast.unparse(n.value.func)=='app.native.on']
    assert len(bound)==3
    install(bound,'native local event registration only',dict(app=s.app,self=s))
    if id=='UC-0003':
        listeners['shown']();assert events==['shown','start']
        s.closed=True;listeners['shown']();assert len(events)==2
    elif id=='UC-0004':
        listeners['minimized']();assert events==['minimize']
        s.closed=True;listeners['minimized']();assert len(events)==1
    else:
        s.close();assert not events and not s.closed
        listeners['closed']();assert s._native_closed and s.closed
        assert events==['release-owned','tray-close','send-close','receive-close']

def db(id):
    t=tree('ui/shell.py'); made=[]
    def new(label='',fn=None,**kv):
        item=El(label,fn);made.append(item);return item
    def select(id):return next(x for x in made if x.attributes.get('data-testid')==id)
    def dialog(return_focus):
        n=new();n.return_focus=return_focus;return n
    env=dict(db_status=lambda _: (False,r'隔離試験: S:\empty-case'),test_owner_runtime=N(owner_root=lambda:'isolated-empty'),
             ui=N(element=new,icon=new,label=new,button=new,row=new),PureWindowsPath=PureWindowsPath,
             dialog_actions=new,dialog_card=new,managed_dialog=dialog,secondary_button=lambda label,fn,testid:new(label,fn)('data-testid='+testid))
    s=N(services=N(pixiv_download_root='empty'))
    shell,=[n.name for n in t.body if isinstance(n,ast.ClassDef) and any(isinstance(n0,ast.FunctionDef) and n0.name=='_build_db_banner' for n0 in n.body)]
    get(t,'_build_db_banner',env,shell)(s)
    entry=select('db-warning-details');dialog=select('db-warning-dialog');close=select('db-warning-close')
    entry.callback()
    if id=='UC-0757':
        assert entry.attributes['aria-haspopup']=='dialog' and dialog.opened and dialog.return_focus is entry
        assert any(x.label==r'隔離試験: S:\empty-case' for x in made)
    elif id=='UC-0758':
        heading=next(x for x in made if x.html_id==dialog.attributes['aria-labelledby'])
        assert dialog.opened and heading.label=='隔離試験の保存先' and heading.attributes['role']=='heading'
        assert dialog.return_focus is entry
    else:
        close.callback()
        assert not dialog.opened and dialog.return_focus is entry

if __name__=='__main__':
    case_id=sys.argv[1]
    group=db if case_id[-4:] in ('0757','0758','0759') else native if case_id[-4:] in ('0003','0004','0005') else failed
    group(case_id);print(case_id+' PASS '+group.__name__)
