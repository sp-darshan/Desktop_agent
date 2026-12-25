import numpy as np
import screen
from brain import TOOLS, Brain, to_action


def make():
    b = Brain(None, lambda *a: None, None)
    b._epoch, b._open = 7, True
    return b


def test_calls_are_matched_to_the_newest_request():
    b = make()
    assert b._call_refusal({"request": 7, "id": 1}) is None
    assert "older" in b._call_refusal({"request": 6, "id": 1})
    assert "older" in b._call_refusal({"id": 1})
    b.cancel()
    assert "over" in b._call_refusal({"request": 7})


def test_late_calls_after_the_end_are_refused():
    b = make()
    b._finish("")
    assert b._call_refusal({"request": 7}) is None  # brief grace period
    b._ended -= 10
    assert "over" in b._call_refusal({"request": 7})


def test_every_tool_requires_the_request_number():
    for f in TOOLS[0]["function_declarations"]:
        assert "request" in f["parameters"]["required"] and f["behavior"] == "BLOCKING"


def test_newline_and_enter_survive_translation():
    assert to_action("type_text", {"text": "a", "press_enter": True}).args == {"text": "a", "enter": True}


def test_difference_ignores_outside_and_focus():
    a, b = np.zeros((180, 320), np.int16), np.zeros((180, 320), np.int16)
    b[10:20, 10:20] = 99
    size = (1920, 1080)
    assert screen.difference(a, b, (0, 0, 1920, 1080), size) == 100
    assert screen.difference(a, b, (600, 0, 1920, 1080), size) == 0
    assert screen.difference(a, b, (0, 0, 1920, 1080), size, [(60, 60, 120, 120)]) == 0
