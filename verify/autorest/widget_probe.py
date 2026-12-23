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
        ns['_build_db_banner'](SimpleNamespace(services=None))
        # Never use the synthetic work fixture; there are no failure rows, no DB, no jobs.
        FailedRecordsView(SimpleNamespace(data_mode='offline-empty',jobs=None,failed_records_available=False))
    ui.run(host='127.0.0.1',port=port,show=False,reload=False,favicon='data:,',show_welcome_message=False)
def main():
    from playwright.sync_api import sync_playwright,expect
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    assert port!=8097
    seen=[]; results={}; observed={}
    with (OUT/'server.log').open('w',encoding='utf-8') as log:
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
                    for id in ['UC-0758','UC-0759','UC-0199']:
                        try:
                            if id=='UC-0199':
                                opener=page.get_by_test_id('failed-menu')
                                opener.click(timeout=3000)
                                expect(page.get_by_test_id('failed-export')).to_be_visible(timeout=2500)
                                page.keyboard.press('Escape')
                                expect(page.get_by_test_id('failed-export')).to_be_hidden(timeout=2500)
                                expect(opener).to_be_focused(timeout=2500)
                                observed[id]='failed-menu → failed-export visible → Escape → menu closed, origin focused'
                            else:
                                opener=page.get_by_test_id('db-warning-details');opener.click(timeout=3000)
                                dia=page.get_by_test_id('db-warning-dialog');expect(dia).to_be_visible(timeout=2500)
                                expect(dia.get_by_text('隔離試験の保存先')).to_be_visible(timeout=2500)
                                if id=='UC-0759':page.get_by_test_id('db-warning-close').click(timeout=2500)
                                else:page.keyboard.press('Escape')
                                expect(dia).to_be_hidden(timeout=2500);expect(opener).to_be_focused(timeout=2500)
                                observed[id]='real DB-banner Details → visible isolated destination → '+('Close' if id=='UC-0759' else 'Escape')+' → hidden, Details focused'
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
