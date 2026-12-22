"""Tests only an explicit set of UI handlers, extracted from the fixed product source.
No PixivVault imports, application startup, media, profiles, sockets or external requests.
"""
import ast
import json
import pathlib
import subprocess
import sys
from types import MethodType, SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from auto133_handlers import compiled, js_handler, method, on, parse, template

HERE = pathlib.Path(__file__).resolve().parent
TOKEN = {"tooltip.id": "5", "button.html_id": "button", "card.html_id": "card",
         "menu.html_id": "menu", "self.hide_dialog.html_id": "dialog",
         "dialog_id": '"dialog"'}


def js(id, source):
    r = subprocess.run(["node", str(HERE / "auto22_ui.cjs"), id],
                       input=json.dumps(source), text=True, encoding="utf-8",
                       capture_output=True, timeout=3)
    if r.returncode:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


def browse(id):
    if id == "UC-0018":
        src = parse("action_controls")
        return js(id, [js_handler(on(src, event, "control")[0], TOKEN)
                       for event in ("focus", "keydown.escape")])
    if id in ("UC-0200", "UC-0201"):
        src = parse("management_dialog")
        env = dict(json=json, focus_region=lambda *_: None)
        bind = compiled(src, "bind_menu_open_focus", env)
        handlers = {}
        menu = NS(html_id="menu", props=lambda *_: None,
                  on=lambda event, *, js_handler: handlers.__setitem__(event, js_handler))
        assert bind(menu) is menu
        return js(id, handlers)
    if id in ("UC-0914", "UC-0915"):
        src = parse("view_history_view")
        before, = on(src, "before-show", "self.dialog")
        capture, = [x for x in ast.walk(src) if isinstance(x, ast.Call) and
                    ast.unparse(x.func) == "self.dialog.on" and x.args and
                    isinstance(x.args[0], ast.Name) and x.args[0].id == "event" and
                    "pvHistoryFocusClaims" in ast.unparse(x)]
        fn = method(src, "_finish_history_resume")
        expr, = [x for x in ast.walk(fn) if isinstance(x, ast.JoinedStr)
                 and any(isinstance(v, ast.Constant) and "pvHistoryFocusClaims" in str(v.value)
                         for v in x.values)]
        splice = {**TOKEN, "json.dumps(self.body.html_id)": '"body"',
                  "json.dumps(self.dialog.html_id)": '"dialog"',
                  "json.dumps(tops, allow_nan=False)": "[11]",
                  "work_id": "null", "preserve_scroll": "false"}
        return js(id, [js_handler(before, TOKEN), js_handler(capture, TOKEN), template(expr, splice)])
    if id == "UC-0696":
        src = parse("recommend_view")
        item, = on(src, "before-show", "self._management_menu")
        return js(id, js_handler(item, TOKEN))
    if id in ("UC-0677", "UC-0702", "UC-0703", "UC-0704"):
        src = parse("recommend_view")
        handlers = {}
        for event in ("before-show", "show", "hide"):
            item, = on(src, event, "menu")
            handlers[event] = js_handler(item, TOKEN)
        return js(id, handlers)
    if id in ("UC-1049", "UC-1010", "UC-1021", "UC-1024", "UC-1025"):
        return js(id, None)
    raise KeyError(id)


class Element:
    """A bare component lifecycle record; no actual DOM or user works."""
    def __init__(self, parent=None):
        self.props = {}
        self.parent = parent
        self.handlers = {}
        self.visible = True
        self.is_deleted = False
        self.children = []
        self.html_id = "notice"
        if isinstance(parent, Element):
            parent.children.append(self)

    @property
    def parent_slot(self):
        return NS(parent=self.parent) if self.parent else None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def set_visibility(self, value): self.visible = value
    def clear(self): self.children.clear()
    def classes(self, _): return self
    def delete(self):
        self.is_deleted = True
        if self.parent and self in self.parent.children:
            self.parent.children.remove(self)
    def on(self, event, callback, *, js_handler):
        self.handlers[event] = (callback, js_handler)


def learning(id):
    ctl = parse("action_controls")
    mg = parse("management_dialog")
    dialog = Element()
    focus = NS()
    parent = Element(dialog)
    classname = type("Dialog", (Element,), {})
    dialog.__class__ = classname
    ref = NS()
    ui = NS(row=lambda: Element(parent), label=lambda msg: NS(
        classes=lambda *_: NS(props={}, text=msg)))
    env = dict(Dialog=classname, ui=ui, secondary_button=lambda label: Element(),
               notice_role=lambda **_: "status", json=json,
               focus_region=lambda *_: None, remember_focus=lambda *_: None)
    compiled(mg, "dismiss_focus_js", env)
    notice = compiled(ctl, "_dialog_notice", env)
    if id == "UC-0011":
        alert, _, close = notice(parent, "ローカル通知", "info", False, ref, lambda: None)
        callback, script = close.handlers["click"]
        calls = js(id, script)
        callback()
        assert alert.is_deleted and parent.visible and dialog.visible
        assert not dialog._pv_notices
        return calls + " | click callback removes only notice, parent visible"
    src = parse("learning_toast")
    canceled = []
    alerts = []
    class Props(dict):
        def __call__(self, value):
            self["attributes"] = value

    class Label:
        def __init__(self, msg):
            self.text = msg
            self.props = Props()
        def classes(self, *_): return self

    row = Element(dialog)
    ui.row = lambda: Element(row)
    ui.label = Label
    env["secondary_button"] = lambda label: Element()
    learn_env = dict(ui=NS(label=Label))
    def nf(message, **kw):
        alert, label, close = notice(kw["within_dialog"], message, kw["type"],
                                     True, kw["return_focus"], kw["on_dismiss"])
        close.props = Props()
        alerts.append((close, label))
        return alert, label, close
    learn_env["notify_action"] = nf
    state = NS(heavy=False, _return_focus=focus, kind=None, row=row,
               band=Element(), _undo_row=Element(), meter=Element(), _clock=lambda: 0,
               _expiry=NS(cancel=lambda: canceled.append(True)), _undo_action="old",
               _deadline=10)
    for name in ("hide", "_show", "_cancel_expiry", "show_gave_up"):
        setattr(state, name, MethodType(compiled(src, name, learn_env), state))
    assert state.show_gave_up("通知A", "回復案A", heavy=True, key="A")
    assert state.band.visible and state.heavy and canceled == [True]
    alerts[0][0].handlers["click"][0]()
    assert not state.band.visible and not state._undo_row.visible and not state.reason_active
    assert state.heavy_key is None and state._undo_action is None and state._deadline is None
    assert state.show_gave_up("通知B", "回復案B", heavy=True, key="B")
    assert state.band.visible and state.heavy_key == "B" and alerts[-1][1].text == "通知B"
    return "重い通知Aの閉じるで帯・操作・期限を解除。通知BにはBのラベルと状態のみ。"


def failed_wire():
    src = parse("failed_records_view")
    wire = compiled(src, "_wire", {})
    calls, page, readback = [], [], []
    spec = NS(root=NS(html_id="root"), _epoch="list", _search_epoch="query",
              _allowed=lambda: True, closed=False, state=NS(query="既存条件"),
              search_input=NS(set_value=readback.append))
    input, button = Element(), Element()
    wire(spec, input, "update:model-value", calls.append, value=True)
    wire(spec, button, "click", lambda: page.append("次ページ"))
    in_call, in_js = input.handlers["update:model-value"]
    pg_call, pg_js = button.handlers["click"]
    trace = js("UC-0215", [in_js, pg_js])
    in_call(NS(args=json.loads(trace)[0]))
    pg_call(NS(args=json.loads(trace)[1]))
    assert calls == ["表示名"] and page == ["次ページ"] and not readback
    spec._search_epoch = "new-render"
    in_call(NS(args=json.loads(trace)[0]))
    assert calls == ["表示名"] and page == ["次ページ"] and readback == ["既存条件"]
    return "検索入力は1回だけ値、クリックは1回だけ値なし。切替前入力は再反映せず現検索値へ復帰。"


def history_hide():
    fn = compiled(parse("view_history_view"), "hide", {})
    observed = []
    state = NS(_open_actions=NS(clear=lambda: observed.append("clear"),
                  set_visibility=lambda v: observed.append(("actions",v))),
             opened=True, generation=12, grid=NS(set_active=lambda v: observed.append(("grid",v))),
             _dialog_hidden=NS(set=lambda: observed.append("hidden")))
    fn(state)
    assert state.opened is False and state.generation == 13
    assert observed == ["clear",("actions",False),("grid",False),"hidden"]
    return "閉鎖で表示状態をfalse、世代更新、操作帯とグリッドを無効化。再表示は未観測。"


def size_chain():
    g = parse("gallery")
    sh = parse("shell")
    shell_set = compiled(sh, "change_card_size", dict(MAX_COLUMNS={"large": 3, "medium": 4, "small": 5}))
    dispatch = compiled(g, "change_size", {})
    apply = compiled(g, "apply_card_size", {})
    notifications, css, persistence = [], [], []
    state = NS(closed=False, card_size="large")
    state.set_card_size = lambda value: setattr(state, "card_size", value)
    gallery = NS(state=state, _viewer_active=True, SIZE_COLS={"large": 3, "medium": 4, "small": 5},
                 grid=NS(style=css.append), _update_size_buttons=lambda: None)
    gallery.apply_card_size = MethodType(apply, gallery)
    store = NS(snapshot=lambda: NS(values={"grid_card_size_mode": state.card_size},revision=1),
               update=lambda value, **kw: persistence.append(value["grid_card_size_mode"]))
    home = NS(closed=False, services=NS(preferences=store), card_size="large", backup_view=None,
              gallery=NS(apply_card_size=lambda _: None), library=None, bookmarks_host=None,
              recommend_view=None, personal_view=NS(apply_card_size=gallery.apply_card_size))
    def notify(s):
        notifications.append(s)
        shell_set(home, s)
    gallery._on_size_change = notify
    for value in ("medium","small","large"):
        dispatch(gallery, value)
        assert home.card_size == state.card_size == value
    assert notifications == persistence == ["medium","small","large"]
    assert css == ["--pv-max-cols:4","--pv-max-cols:5","--pv-max-cols:3"]
    return "ギャラリー→親→個人ランキング側を3サイズ、各1通知・1反映。タブ往復なし。"


def main(id):
    if id in ("UC-0303", "UC-0011"):
        return learning(id)
    if id == "UC-0215":
        return failed_wire()
    if id == "UC-0912":
        return history_hide()
    if id == "UC-0784":
        return size_chain()
    return browse(id)


if __name__ == "__main__":
    print(json.dumps({"id":sys.argv[1],"observed":main(sys.argv[1])},ensure_ascii=True))
