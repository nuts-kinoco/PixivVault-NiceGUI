"""Only inspect/execute production predicate and view-refresh code. No work or record objects."""
import ast
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as Stub

import pytest
from nicegui import Client, ui

from pixivvault_nicegui import services
from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.bookmark_run import BookmarkCandidate
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
from pixivvault_nicegui.ui import shell

ROOT = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui'


def source(relative):
    path = ROOT / relative
    return ast.parse(path.read_bytes(), filename=str(path))


def execute(nodes, values):
    tree = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
    exec(compile(tree, '<production predicates; no work objects>', 'exec'), values)
    return values


def assigns(node, name):
    return isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)


def kind_decision(kind, services_stub, *, storage=None, current=False, retained=False):
    # Execute actual first decisions and the unchanged pure media receipt
    # decision. Replace entire branches that would look up stored contents.
    fn = next(n for n in source('bookmark_run.py').body if getattr(n, 'name', '') == 'classify_native')
    loop = next(n for n in fn.body if isinstance(n, ast.For))
    idx = next(i for i,n in enumerate(loop.body) if assigns(n, 'local_projection'))
    chain = loop.body[idx+1]
    cursor = chain
    while isinstance(cursor, ast.If):
        check = ast.unparse(cursor.test)
        if check == "kind == 'illustration'":
            result = cursor.orelse[-1]
            assert assigns(result, 'difference')
            cursor.body = ast.parse("difference = 'existing illustration branch'").body
            cursor.orelse = ast.parse('check_receipt_boundary()').body + [result]
            break
        cursor = cursor.orelse[0]
    else:
        pytest.fail('could not isolate the local kind decision from work lookups')
    def check_receipt_boundary():
        assert not (kind == 'novel' and getattr(services_stub, '_novel_writer_unavailable', False)), (
            'held novel reached the absent writer proof branch')
    return execute([chain], dict(kind=kind, services=services_stub, storage=storage, aid=None, skipped=0, current=current,
                                 check_receipt_boundary=check_receipt_boundary,
                                 retained=retained, Difference=Difference))['difference']


@pytest.mark.parametrize('hold', [False, True, None])
@pytest.mark.parametrize('proof', ['none', 'current', 'retained'])
def test_local_classification_for_mixed_media(hold, proof):
    saved = proof != 'none'
    settings = Stub() if hold is None else Stub(_novel_writer_unavailable=hold)
    proof_state = dict(current=proof=='current', retained=proof=='retained')
    novel = kind_decision('novel', settings, **proof_state)
    ugoira = kind_decision('ugoira', settings, **proof_state)
    illust = kind_decision('illustration', settings, retained=saved)
    ordinary = Difference.SKIPPED if saved else Difference.NEW
    assert novel == (Difference.UNKNOWN if hold else ordinary)
    assert ugoira == ordinary and illust == 'existing illustration branch'
    assert BookmarkCandidate.eligible.fget(Stub(difference=novel)) == (not hold and not saved)
    assert BookmarkCandidate.eligible.fget(Stub(difference=ugoira)) == (not saved)


@pytest.mark.parametrize('kind', ['novel','ugoira','illustration'])
@pytest.mark.parametrize('author_held', [False, True])
def test_existing_author_hold_and_zip_precede_writer_hold(kind, author_held):
    state = Stub(_novel_writer_unavailable=True)
    storage = Stub(author_held=lambda _: author_held, _candidates=lambda _: True)
    expected = Difference.UNKNOWN if author_held else Difference.SKIPPED
    decision = kind_decision(kind,state,storage=storage)
    assert decision == expected and not BookmarkCandidate.eligible.fget(Stub(difference=decision))


def label_from_scope(settings):
    # Very narrow method slice: no NiceGUI view object, no widgets, no actions.
    cls = next(n for n in source('ui/unified_download_view.py').body if getattr(n,'name','')=='UnifiedDownloadView')
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and any(assigns(s,'novels_held') for s in n.body))
    start = next(i for i,n in enumerate(fn.body) if assigns(n,'native'))
    end = next(i for i,n in enumerate(fn.body) if isinstance(n, ast.Expr)
               and ast.unparse(n.value).startswith('self.bm_scope.set_text'))
    out = []
    execute(fn.body[start:end+1],dict(self=Stub(services=settings,target_type='both',bm_scope=Stub(set_text=out.append))))
    return out[0]


@pytest.mark.parametrize('before,after', [(True,False),(False,True)])
@pytest.mark.parametrize('settings_open', [False, True])
def test_refresh_rebuilds_scope_from_published_service_without_opening_a_page(monkeypatch,before,after,settings_open):
    def config(held):
        return Stub(closing=False,_novel_writer_unavailable=held,managed_downloads=Stub(),author_media=True)

    previous, replacement = config(before),config(after)
    fake_app=Stub(state=Stub(**{services._APP_KEY:replacement}))
    old_label=label_from_scope(previous)
    events=[]
    client=Stub()
    page = nullcontext()
    page.clear = lambda: events.append('clear-settings')
    mock_draft = object()
    draft = Stub(opened=True,_finishing=False,native_profile=Stub(capture_draft=lambda:mock_draft),
                 capture_draft=lambda:mock_draft)
    def restored(pref,*,profile_draft):
        assert pref is mock_draft and profile_draft is mock_draft
        events.append('restore-settings')
    dropdown = Stub(restore_draft=restored)
    live = Stub(services=previous, closed=False, client=client, dark_mode=Stub(value=True),
                close=lambda:events.append('close-old'), _open_settings_view=lambda:draft if settings_open else None)
    other=Stub(services=object(),closed=False,refresh_open_settings=lambda _:pytest.fail('unrelated client'))
    client=type('ClientStub',(nullcontext,),{})(client)
    client.pixivvault_shell=live
    client.pixivvault_profile_page=page
    live.client=client
    monkeypatch.setattr(Client,'instances',{1:client,2:Stub(pixivvault_shell=other)})
    factory = shell.DemoShell.refresh_open_settings
    live.refresh_open_settings=lambda p:factory(live,p)
    def rebuild(settings, *, track_client):
        assert settings is replacement
        events.append(label_from_scope(settings))
        return Stub(dark_mode=Stub(value=True),open_preferences=lambda:events.append('open-settings'),
                    _open_settings_view=lambda:dropdown)
    monkeypatch.setattr(shell,'DemoShell',rebuild)
    monkeypatch.setattr(shell,'app',fake_app)
    monkeypatch.setattr(shell,'ui',Stub(context=Stub(client=client)))
    def reload_only():
        # This represents only the next page callback, not a browser/HTTP call.
        events.append('reload')
        shell.build_demo_page()
    monkeypatch.setattr(ui.navigate,'reload',reload_only)
    NativeProfileActivation._reload_shells(previous)
    new_label=label_from_scope(replacement)
    assert ('保留' in old_label) == before
    assert ('保留' in new_label) == after and old_label != new_label
    assert events == (['close-old','clear-settings',new_label,'open-settings','restore-settings']
                      if settings_open else ['reload',new_label,'close-old'])
