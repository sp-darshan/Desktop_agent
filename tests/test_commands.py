import pytest
from commands import Action, STOP, is_incomplete, parse, parse_instant, parse_number, parse_yes_no, pause_ms


def click(name, button="left", clicks=1):
    return Action("click", {"name": name, "button": button, "clicks": clicks})


def hot(*keys):
    return Action("hotkey", {"keys": list(keys)})


down = Action("scroll", {"direction": "down", "amount": 6})


@pytest.mark.parametrize("text,expected", [
    ("Scroll down", [down]),
    ("Okay, please scroll down.", [down]),
    ("scroll up a lot", [Action("scroll", {"direction": "up", "amount": 15})]),
    ("Click compose", [click("compose")]),
    ("click on the Save button", [click("Save")]),
    ("Double click recycle bin", [click("recycle bin", clicks=2)]),
    ("right-click Documents", [click("Documents", "right")]),
    ("Type hello world", [Action("type", {"text": "hello world", "enter": False})]),
    ("type bread and butter", [Action("type", {"text": "bread and butter", "enter": False})]),
    ("type hello and press enter", [Action("type", {"text": "hello", "enter": True})]),
    ("Press control S", [hot("ctrl", "s")]),
    ("Press control is", [hot("ctrl", "s")]),
    ("press control see", [hot("ctrl", "c")]),
    ("press control end", [hot("ctrl", "end")]),
    ("press control shift T", [hot("ctrl", "shift", "t")]),
    ("press page down", [hot("pagedown")]),
    ("press the down arrow", [hot("down")]),
    ("Open Notepad", [Action("open_app", {"name": "Notepad"})]),
    ("switch to chrome", [Action("focus_window", {"name": "chrome"})]),
    ("New Tab", [hot("ctrl", "t")]),
    ("Undo", [hot("ctrl", "z")]),
    ("back", [hot("alt", "left")]),
    ("backspace", [hot("backspace")]),
    ("A newline", [hot("enter")]),
    ("go to the next line", [hot("enter")]),
    ("scroll down on a little bit", [Action("scroll", {"direction": "down", "amount": 2})]),
    ("close settings", [Action("close_window", {"name": "settings"})]),
    ("move the cursor down", [Action("move", {"dx": 0, "dy": 150, "direction": "down"})]),
    ("move cursor to compose", [Action("move", {"name": "compose"})]),
    ("Stop", [STOP]),
    ("Click settings and scroll down", [click("settings"), down]),
    ("open notepad and then type hello there", [Action("open_app", {"name": "notepad"}),
                                               Action("type", {"text": "hello there", "enter": False})]),
    ("open notepad and type salt and pepper", [Action("open_app", {"name": "notepad"}),
                                              Action("type", {"text": "salt and pepper", "enter": False})]),
])
def test_direct(text, expected):
    assert parse(text) == expected


@pytest.mark.parametrize("text", [
    "Open the second search result", "click the first link", "click that", "reply to this but don't send it",
    "write an email to my manager", "type hello in the search box", "type hello and click send",
    "find cheap flights to Delhi", "click save and close", "what is on my screen", "press is", "press control banana",
    "scroll down to the comments", "click it", "exit this page", "clear", "delete", "remove", "close that", "", "um",
])
def test_goes_to_gemini(text):
    assert parse(text) is None


def test_instant_is_only_harmless_commands():
    assert parse_instant("scroll down") == down
    assert parse_instant("Stop") == STOP
    for t in ("undo", "click save", "type hello", "open notepad", "close window", "scroll"):
        assert parse_instant(t) is None


def test_pause_and_incomplete():
    assert pause_ms(parse("type hello")) > pause_ms(parse("click save"))
    assert all(map(is_incomplete, ("click", "click on the", "open", "scroll down and")))
    assert not any(map(is_incomplete, ("save", "stop", "click save", "undo", "type what is this for a")))


def test_finish():
    from commands import finish_ms
    assert finish_ms("type hello") > finish_ms("click save")
    assert finish_ms("open the") > finish_ms("open the file")


def test_answers():
    assert [parse_number(t) for t in ("three", "number 2", "Two.", "to", "ten", "hello")] == [3, 2, 2, 2, None, None]
    assert [parse_yes_no(t) for t in ("Yes.", "go ahead", "no", "stop", "maybe")] == [True, True, False, False, None]
