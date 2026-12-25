import pytest
from commands import Action
from guards import TaskGuard, confirmation_reason as why

C = lambda **k: Action("click", k)
K = lambda *k: Action("hotkey", {"keys": list(k)})
T = lambda text, enter=False: Action("type", {"text": text, "enter": enter})


@pytest.mark.parametrize("action,ctx", [
    (Action("close_window", {"name": "Settings"}), {}), (C(name="Close"), {"target": "Close [window close button]"}), (C(name="Send"), {}), (C(id=4), {"target": "Delete forever"}), (C(x=1, y=2, target="Pay now"), {}),
    (K("delete"), {}), (K("alt", "f4"), {}), (K("enter"), {"process": "WindowsTerminal.exe"}),
    (T("dir", True), {"process": "cmd.exe"}), (T("rm x\n"), {"process": "Code.exe"}),
    (T("hi", True), {"process": "chrome.exe", "title": "WhatsApp - Google Chrome"}),
    (K("enter"), {"focused": "Submit"}), (K("space"), {"focused": "Delete"}),
])
def test_needs_yes(action, ctx):
    assert why(action, **ctx)


@pytest.mark.parametrize("action,ctx", [
    (K("enter"), {"process": "Code.exe", "focused": "agent.py"}), (C(name="Compose"), {}), (C(name="Close"), {"target": "Close"}), (C(name="Sender"), {}), (T("send it"), {"process": "cmd.exe"}),
    (T("weather", True), {"process": "chrome.exe", "title": "Google"}), (K("ctrl", "c"), {"process": "cmd.exe"}),
])
def test_runs_immediately(action, ctx):
    assert why(action, **ctx) is None


def test_repeat_refused():
    g = TaskGuard()
    assert g.refuse(C(id=1)) is None
    g.record(C(id=1), changed=False)
    assert "no visible effect" in g.refuse(C(id=1))
    assert g.refuse(C(id=2)) is None
    g.record(T("hello"), changed=True)
    assert "already done" in g.refuse(T("hello"))


def test_scroll_may_repeat_until_nothing_moves():
    g, s = TaskGuard(), Action("scroll", {"direction": "down", "amount": 6})
    g.record(s, True)
    assert g.refuse(s) is None
    g.record(s, False)
    assert g.refuse(s)


def test_step_limit():
    g = TaskGuard(max_steps=2)
    g.record(C(id=1), True); g.record(C(id=2), True)
    assert "limit" in g.refuse(C(id=3))


def test_ids_never_reused():
    from ui_index import IdBook
    b = IdBook()
    a, c = b.assign([("a",), ("c",)])
    assert b.assign([("c",), ("d",)])[0] == c
    assert b.assign([("a",)])[0] not in (a, c)


def test_matching():
    from ui_index import Element, find
    e = lambda i, n, x=0: Element(i, "button", n, (x, 0, x + 50, 20), 1)
    names = lambda q, *els: [m.id for m in find(q, els)]
    assert names("save", e(1, "Save"), e(2, "Save as", 100)) == [1]
    assert names("compose", e(1, "Compose (Ctrl+N)"), e(2, "Inbox", 100)) == [1]
    assert names("note pad", e(1, "Notepad")) == [1]
    assert names("reply", e(1, "Reply"), e(2, "Reply", 100)) == [1, 2]
    assert names("reply", e(1, "Reply"), Element(2, "link", "Reply", (5, 5, 20, 15), 1)) == [2]
    assert names("banana", e(1, "Save")) == []


def test_repeat_of_resolved_element():
    from ui_index import Element
    g, e = TaskGuard(), Element(7, "button", "Save", (0, 0, 9, 9), 1, ref=object())
    g.record(C(name="save", element=e), True)
    assert g.refuse(C(name="save", element=e))


def test_repeat_ignores_reworded_target():
    g = TaskGuard()
    g.record(C(x=5, y=5, target="Save"), True)
    assert g.refuse(C(x=5, y=5, target="the save button"))
