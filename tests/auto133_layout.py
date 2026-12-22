"""Standalone contracts for blank layout/title controls, without package imports."""
import ast
import math
import sys
from types import SimpleNamespace as NS, MethodType
from auto133_handlers import ROOT, compiled, js_handler, node, on, parse

def check(id):
    if id in ('UC-0101','UC-0102','UC-0103'):
        t=parse('bookmark_view')
        preview,=[n for n in ast.walk(t) if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id=='preview_node']
        from auto133_handlers import template
        selector=template(preview.value,{'preview.html_id':'plain-label'})
        ev={'UC-0101':'focusin','UC-0102':'focusout','UC-0103':'keydown.escape'}[id]
        item,=on(t,ev,'self.scroll'); assert node(id,js_handler(item,{'preview_node':selector})) is True
    elif id in ('UC-1043','UC-1044'):
        text=(ROOT/'verified_image.js').read_text(encoding='utf8')
        # The standalone, previously inspected LoadingStatus component ends before the image component.
        assert text.count('const LoadingStatus = {')==1
        part=text.split('const LoadingStatus = ',1)[1].split('\nexport default {',1)[0].strip()
        assert part.endswith('};') and 'fetch(' not in part
        assert node(id,part[:-1]) is True
    elif id=='UC-0343':
        tree=parse('learning_view');item,=on(tree,'summary-resize','self.root')
        assert ast.unparse(item.args[1])=='self._on_summary_resize'
        args=node(id,js_handler(item,{}))
        assert args=={'width':1620,'height':800,'top':123}
        s=NS(active=True,state=NS(closed=False),_summary_open=True,_prepare_summary=lambda:None,_render_summary=lambda:None)
        env={}
        s._payload=compiled(tree,'_payload',env)
        s.set_summary_viewport=MethodType(compiled(tree,'set_summary_viewport',env),s)
        handle=compiled(tree,'_on_summary_resize',env);handle(s,NS(args=args))
        assert s._summary_cols==3 and s._summary_width==900 and s._summary_height==180
        handle(s,NS(args={'width':640,'height':500,'top':123}))
        assert s._summary_cols==1 and s._summary_width==276 and s._summary_height==365
        handle(s,NS(args={'width':0,'height':500}));assert s._summary_viewport==(640,500)
    elif id=='UC-0344':
        tree=parse('learning_view');item,=on(tree,'trend-measure','self.root')
        assert ast.unparse(item.args[1])=='self._on_trend_measure'
        args=node(id,js_handler(item,{}));assert args=={'width':1800,'height':800,'viewport':142,'aspect':1}
        layout=ast.parse((ROOT.parent/'learning_trend_layout.py').read_text(encoding='utf8'))
        cls,=[n for n in layout.body if isinstance(n,ast.ClassDef) and n.name=='PreferenceCapacity']
        env={'math':math};exec(compile(ast.Module(body=[cls],type_ignores=[]),'local_capacity','exec'),env);compiled(layout,'layout_mode',env)
        handle=compiled(tree,'_on_trend_measure',env)
        T=type('Control',(),{'set_visibility':lambda s,v:setattr(s,'visible',v),'props':lambda s,v:setattr(s,'mode',v)})
        controls=[T() for _ in range(4)]
        s=NS(discovery=object(),state=NS(closed=False,current_artwork=None),_review_open=False,_trend_mode='rail',_trend_capacity=env['PreferenceCapacity'](),trend_layout=controls[0],settings_button=controls[1],settings_panel=controls[2],trend_button=controls[3],_settings_open=False,_trend_open=False,_set_trend_open=lambda val:None,_trend_snapshot=None)
        handle(s,NS(args=args));assert s._trend_mode=='rail' and s._trend_rail_rows==6 and controls[0].mode=='data-mode=rail'
        handle(s,NS(args={**args,'viewport':10}));assert s._trend_rail_rows==1
        handle(s,NS(args={**args,'viewport':float('nan')}));assert s._trend_rail_rows==1
    else: raise ValueError(id)
if __name__=='__main__': check(sys.argv[1]);print(sys.argv[1]+' PASS local layout event')
