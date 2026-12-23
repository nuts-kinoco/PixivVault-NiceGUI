"""Candidate-J offline, work-free test of actual Quasar widgets. Own loopback only."""
import ast, json, os, socket, sys, subprocess, time, traceback
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from urllib.request import build_opener,ProxyHandler,Request
from urllib.parse import urlparse
BASE=Path(__file__).resolve().parents[2]
OUT=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE/'src'))
HTTP=build_opener(ProxyHandler({}))
def serve(port):
    # Limit all Python client-side sockets (only the private browser transport is local).
    def audit(event,args):
        if event=='socket.connect' and isinstance(args[1],tuple) and args[1][0] not in ('127.0.0.1','::1'):
            raise RuntimeError('external access disallowed')
    sys.addaudithook(audit)
    from nicegui import ui,app
    from pixivvault_nicegui.ui.management_dialog import install_focus_recovery,managed_dialog
    from pixivvault_nicegui.ui.action_controls import dialog_actions,dialog_card,secondary_button
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
    src=BASE/'src/pixivvault_nicegui/ui/shell.py'
    meth=next(n for c in ast.parse(src.read_text('utf-8')).body if getattr(c,'name','')=='DemoShell' for n in c.body if getattr(n,'name','')=='_build_db_banner')
    ns=dict(ui=ui,PureWindowsPath=PureWindowsPath,managed_dialog=managed_dialog,dialog_card=dialog_card,dialog_actions=dialog_actions,secondary_button=secondary_button,
           db_status=lambda s:(True,'isolated: S:/display-only-not-opened/db'),test_owner_runtime=SimpleNamespace(owner_root=lambda:OUT))
    exec(compile(ast.Module(body=[meth],type_ignores=[]),str(src),'exec'),ns)
    @app.get('/ready')
    def ready(): return 'autorest-owned-widget'
    @app.post('/finish')
    def finish():app.shutdown();return 'ok'
    @ui.page('/')
    def widget():
        install_focus_recovery(ui.context.client)
        ui.add_css(CSS)
        from pixivvault_nicegui.author_media import AuthorMediaService
        from pixivvault_nicegui.ui.author_media_view import AuthorMediaView
        from threading import RLock
        from uuid import uuid4
        import sqlite3
        svc=SimpleNamespace(closing=False)
        source=AuthorMediaService.__new__(AuthorMediaService)
        source.lock=RLock();source.closed=False;source.services=svc
        source.path=OUT/'runtime'/('only-author-settings-'+uuid4().hex+'.sqlite3')
        svc.author_media=source
        root=ui.element('section').props('data-epoch=0')
        parent=SimpleNamespace(services=svc,root=root,author_targets=[SimpleNamespace(user_id='1',display_name='local settings fixture',origin='local')], author_revision=1,target_mode='author',epoch=0,_valid=lambda:True)
        with root: panel=AuthorMediaView(parent)
        def repair():
            with sqlite3.connect(source.path) as db:
                db.execute('CREATE TABLE author_targets(author_id TEXT PRIMARY KEY,target_type TEXT,revision INTEGER NOT NULL)')
            mark.set_text('schema ready')
        ui.button('repair empty isolated schema',on_click=repair).props('data-testid=harness-repair')
        mark=ui.label().props('data-testid=harness-mark')
    ui.run(host='127.0.0.1',port=port,show=False,reload=False,favicon='data:,',show_welcome_message=False)
def main():
    from playwright.sync_api import sync_playwright,expect
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    assert port!=8097
    seen=[]; results={}; observed={}
    with (OUT/'author-server.log').open('w',encoding='utf-8') as log:
        srv=subprocess.Popen([sys.executable,'-B',str(Path(__file__).resolve()),'serve',str(port)],stdout=log,stderr=subprocess.STDOUT,cwd=OUT,env=os.environ.copy())
        try:
            for _ in range(100):
                if srv.poll() is not None:raise RuntimeError('server exited')
                try:
                    if HTTP.open(base+'/ready',timeout=.4).read()==b'"autorest-owned-widget"':break
                except OSError:pass
                time.sleep(.1)
            else: raise RuntimeError('ready timed out')
            with sync_playwright() as pw:
                br=pw.chromium.launch(headless=True,args=['--disable-background-networking','--disable-sync','--proxy-server=http://127.0.0.1:1','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
                try:
                    ctx=br.new_context(service_workers='block')
                    def gate(rt):
                        u=urlparse(rt.request.url)
                        if u.hostname=='127.0.0.1' and u.port==port:rt.continue_()
                        else:seen.append(str(u.hostname));rt.abort()
                    ctx.route('**/*',gate)
                    page=ctx.new_page()
                    page.goto(base,wait_until='domcontentloaded')
                    for id in ['UC-0072']:
                        try:
                            retry=page.get_by_test_id('author-media-setting-retry')
                            status=page.get_by_test_id('author-media-setting-status')
                            expect(status).to_have_text('個別設定を読み込めませんでした',timeout=4000)
                            expect(retry).to_be_visible()
                            page.get_by_test_id('harness-repair').click()
                            expect(page.get_by_test_id('harness-mark')).to_have_text('schema ready')
                            retry.click()
                            expect(status).to_have_text('作者個別対象: 解除済み（両方）',timeout=4000)
                            expect(retry).to_be_hidden()
                            observed[id]='same isolated author slot; real SQLite SELECT initially fails (missing table); empty schema restored, clicked actual Retry; no saved target in same DB; cleared/both shown, Retry hidden'
                            results[id]='PASS'
                        except Exception as exc:
                            results[id]='ASSERTION_OR_HARNESS_FAILURE';observed[id]=str(exc)[:1100]
                            page.goto(base,wait_until='domcontentloaded')
                finally:br.close()
        finally:
            if srv.poll() is None:
                try: HTTP.open(Request(base+'/finish',method='POST'),timeout=2).read()
                except OSError:pass
                try:srv.wait(timeout=5)
                except subprocess.TimeoutExpired:srv.terminate();srv.wait(timeout=3)
    print(json.dumps(dict(results=results,observed=observed,blocked_hosts=seen,port=port),ensure_ascii=False))
if __name__ in ('__main__','__mp_main__'):
    if sys.argv[1:2]==['serve']:serve(int(sys.argv[2]))
    else:main()
