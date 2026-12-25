"""Turn recognised speech into actions with plain rules. No AI, no side effects.

parse() returns a list of actions, or None when the words are not a direct
command and should go to Gemini instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Action:
    kind: str  # click | type | hotkey | scroll | open_app | focus_window | close_window | move | stop | wait
    args: dict = field(default_factory=dict)

    def describe(self) -> str:
        a = self.args
        if self.kind == "click":
            what = a.get("name") or a.get("target") or f"({a.get('x')}, {a.get('y')})"
            verb = "Right-click" if a.get("button") == "right" else "Double-click" if a.get("clicks") == 2 else "Click"
            return f"{verb} {what}"
        if self.kind == "type":
            return f"Type \"{a['text'][:40]}\"" + (" + Enter" if a.get("enter") else "")
        if self.kind == "hotkey":
            return "Press " + "+".join(a["keys"])
        if self.kind == "scroll":
            return f"Scroll {a['direction']}"
        if self.kind == "close_window":
            return f"Close {a['name']}"
        if self.kind == "move":
            return f"Move pointer {'to ' + str(a.get('name') or a.get('target') or 'point') if 'dx' not in a else a['direction']}"
        if self.kind in ("open_app", "focus_window"):
            return f"{'Open' if self.kind == 'open_app' else 'Switch to'} {a['name']}"
        return self.kind.capitalize()


STOP = Action("stop")
_FILLER = re.compile(r"^(?:(?:please|okay|ok|um|uh|hey|now|and|then|so|can you|could you|just)\b[\s,]*)+", re.I)
_VERBS = r"(?:double[ -]?click|right[ -]?click|click|tap|select|type|write|press|hit|scroll|page|open|launch|start|switch|go|new|close|copy|paste|cut|undo|redo|save|stop|reopen|refresh|minimize|maximize|move|exit|quit|backspace)"
_SPLIT = re.compile(rf"[\s,.]+(?:and then|and|then)\s+(?={_VERBS}\b)", re.I)
# Words that point at something only a model looking at the screen can resolve.
_NEEDS_EYES = re.compile(
    r"\b(this|that|it|these|those|here|there|first|second|third|fourth|fifth|last|next|previous|result|"
    r"which|every|all|any|below|above|left|right|top|bottom)\b", re.I)

_FIXED = {
    "copy": ["ctrl", "c"], "copy that": ["ctrl", "c"], "paste": ["ctrl", "v"], "paste that": ["ctrl", "v"],
    "cut": ["ctrl", "x"], "undo": ["ctrl", "z"], "undo that": ["ctrl", "z"], "redo": ["ctrl", "y"],
    "select all": ["ctrl", "a"], "save": ["ctrl", "s"], "save file": ["ctrl", "s"],
    "new tab": ["ctrl", "t"], "open new tab": ["ctrl", "t"], "open a new tab": ["ctrl", "t"],
    "close tab": ["ctrl", "w"], "close the tab": ["ctrl", "w"], "close this tab": ["ctrl", "w"],
    "reopen tab": ["ctrl", "shift", "t"], "next tab": ["ctrl", "tab"], "switch tab": ["ctrl", "tab"],
    "previous tab": ["ctrl", "shift", "tab"], "switch window": ["alt", "tab"], "switch windows": ["alt", "tab"],
    "close window": ["alt", "f4"], "close the window": ["alt", "f4"], "close this window": ["alt", "f4"],
    "go back": ["alt", "left"], "go forward": ["alt", "right"], "refresh": ["f5"], "refresh page": ["f5"],
    "refresh the page": ["f5"], "show desktop": ["win", "d"], "minimize window": ["win", "down"],
    "maximize window": ["win", "up"], "back": ["alt", "left"], "forward": ["alt", "right"],
    "backspace": ["backspace"], "enter": ["enter"], "escape": ["esc"], "new line": ["enter"], "newline": ["enter"],
    "a new line": ["enter"], "a newline": ["enter"], "next line": ["enter"], "go to the next line": ["enter"],
    "go to next line": ["enter"], "exit full screen": ["f11"], "full screen": ["f11"],
}
_STOPS = {"stop", "cancel", "stop it", "stop that", "never mind"}
_KEYS = {
    "control": "ctrl", "ctrl": "ctrl", "alt": "alt", "shift": "shift", "windows": "win", "window": "win",
    "win": "win", "enter": "enter", "return": "enter", "escape": "esc", "esc": "esc", "tab": "tab",
    "space": "space", "spacebar": "space", "backspace": "backspace", "delete": "delete", "home": "home",
    "end": "end", "up": "up", "down": "down", "left": "left", "right": "right", "insert": "insert",
}
_NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine".split())}
_NUMBERS.update({"to": 2, "too": 2, "for": 4, "won": 1})


# How letter names tend to be transcribed. Only trusted straight after a modifier key ("control is" = Ctrl+S).
_LETTERS = {"is": "s", "us": "s", "as": "s", "ess": "s", "yes": "s", "see": "c", "sea": "c", "ay": "a", "hey": "a",
            "be": "b", "bee": "b", "we": "v", "vee": "v", "ex": "x", "axe": "x", "zed": "z", "zee": "z", "why": "y",
            "tea": "t", "tee": "t", "pee": "p", "are": "r", "you": "u", "eff": "f", "oh": "o", "kay": "k", "okay": "k",
            "en": "n"}


def _clean(text: str) -> str:
    text = _FILLER.sub("", text.strip())
    text = re.sub(r"[\s,]+(please|now)[.!?]*$", "", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip(" ,.!?")


def _keys(spoken: str) -> list[str] | None:
    words = re.sub(r"\b(the|key|button|arrow|plus|and)\b|\+", " ", spoken.lower()).split()
    out: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        if w == "page" and i + 1 < len(words) and words[i + 1] in ("up", "down"):
            out.append("page" + words[i + 1])
            i += 1
        elif w in _KEYS:
            out.append(_KEYS[w])
        elif w in _LETTERS and out and out[-1] in ("ctrl", "alt", "shift", "win") and i == len(words) - 1:
            out.append(_LETTERS[w])
        elif re.fullmatch(r"[a-z0-9]|f([1-9]|1[0-2])", w):
            out.append(w)
        elif w in _NUMBERS and w not in ("to", "too", "for", "won"):
            out.append(str(_NUMBERS[w]))
        else:
            return None
        i += 1
    mods = ("ctrl", "alt", "shift", "win")
    # Exactly one ordinary key, last. Anything else was probably misheard.
    if not out or any(k in mods for k in out[-1:]) and out != ["win"] or any(k not in mods for k in out[:-1]):
        return None
    return out


def _one(part: str) -> Action | None:
    text = _clean(part)
    low = text.lower()
    if low in _STOPS:
        return STOP
    if low in _FIXED:
        return Action("hotkey", {"keys": list(_FIXED[low])})

    if m := re.fullmatch(r"(?:scroll|page|go) (up|down)(?: (?:on |by )?(a little bit|a little|a bit|slightly|a lot|more|again|further))?", low):
        size = {"a lot": 15, "slightly": 2}.get(m[2] or "", 2 if re.search(r"little|bit", m[2] or "") else 6)
        return Action("scroll", {"direction": m[1], "amount": size})
    if m := re.fullmatch(r"(?:scroll|go) to (?:the )?(top|bottom)(?: of (?:the )?page)?", low):
        return Action("hotkey", {"keys": ["ctrl", "home" if m[1] == "top" else "end"]})

    if m := re.match(r"(?:type|write)\s+(.+)", text, re.I | re.S):
        body = m[1]
        enter = False
        if e := re.search(r"[\s,.]+(?:and |then |and then )(?:press|hit) (?:enter|return)$", body, re.I):
            body, enter = body[: e.start()], True
        # "write an email to..." asks for composed text; "in the search box" needs a target.
        if low.startswith("write ") and re.match(r"(an?|the|some|me|about|down)\b", body, re.I):
            return None
        if re.search(rf"\b(?:and|then)\s+{_VERBS}\b", body, re.I) or re.search(
            r"\b(?:in|into|on) (?:the |this |that )?(?:\w+ ){0,3}(?:box|field|bar|input|area|document|cell)$", body, re.I):
            return None
        return Action("type", {"text": body, "enter": enter})

    if m := re.fullmatch(r"(?:press|hit) (.+)", low):
        keys = _keys(m[1])
        return Action("hotkey", {"keys": keys}) if keys else None

    if m := re.fullmatch(r"move (?:the |my )?(?:mouse|cursor|pointer) (?:to the )?(up|down|left|right)(?: (a little bit|a little|a bit|slightly|a lot|more))?", low):
        step = 400 if m[2] == "a lot" else 40 if m[2] and m[2] != "more" else 150
        dx, dy = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}[m[1]]
        return Action("move", {"dx": dx * step, "dy": dy * step, "direction": m[1]})
    if m := re.fullmatch(r"(?:move|put|bring) (?:the |my )?(?:mouse|cursor|pointer) (?:to|over|on|onto) (?:the )?(.+)", text, re.I):
        return None if _NEEDS_EYES.search(m[1]) or len(m[1].split()) > 6 else Action("move", {"name": m[1]})

    if m := re.fullmatch(r"(double[ -]?click|right[ -]?click|click|tap|select)(?: on)? (?:the )?(.+)", text, re.I):
        name = re.sub(r"\s+(button|link|tab|icon|menu|option|checkbox)$", "", m[2], flags=re.I)
        if not name or len(name.split()) > 6 or _NEEDS_EYES.search(name):
            return None
        verb = m[1].lower()
        return Action("click", {"name": name, "button": "right" if verb.startswith("right") else "left",
                                "clicks": 2 if verb.startswith("double") else 1})

    if m := re.fullmatch(r"(?:switch|go) to (?:the )?(.+?)(?: window| app)?", text, re.I):
        name = m[1]
        return None if _NEEDS_EYES.search(name) or len(name.split()) > 4 else Action("focus_window", {"name": name})
    if m := re.fullmatch(r"(?:close|exit|quit) (?:the )?(.+?)(?: window| app)?", text, re.I):
        name = m[1]
        vague = _NEEDS_EYES.search(name) or re.search(r"\b(tab|page|dialog|popup|menu|file)\b", name, re.I) or len(name.split()) > 4
        return None if vague else Action("close_window", {"name": name})
    if m := re.fullmatch(r"(?:open|launch|start) (?:the )?(.+?)(?: app)?", text, re.I):
        name = m[1]
        return None if _NEEDS_EYES.search(name) or len(name.split()) > 4 else Action("open_app", {"name": name})
    return None


def parse(text: str) -> list[Action] | None:
    """All-or-nothing: one part we don't understand sends the whole request to Gemini."""
    text = _clean(text)
    if not text:
        return None
    if whole := _one(text):
        # A click name containing "and <verb>" is really two commands.
        if whole.kind == "type" or not _SPLIT.search(text):
            return [whole]
    parts = _SPLIT.split(text)
    if len(parts) == 1:
        return None
    # Everything after "type" is dictation, so typing must be the last part.
    for i, p in enumerate(parts):
        if re.match(r"(?:type|write)\b", _clean(p), re.I):
            tail = text[text.lower().rindex(p.lower()):] if i == len(parts) - 1 else None
            if tail is None:
                rest = " and ".join(parts[i:])
                parts = parts[:i] + [rest]
            break
    actions = [_one(p) for p in parts]
    return None if any(a is None or a == STOP for a in actions) else actions  # type: ignore[return-value]


def parse_instant(partial: str) -> Action | None:
    """Commands safe enough to run before the speaker has finished."""
    a = _one(partial)
    return a if a and a.kind in ("stop", "scroll") else None


def maybe_instant(partial: str) -> bool:
    """Could these first words still become an instant command?"""
    return bool(re.match(r"(scroll|page|roll|stop|cancel|go$|go (up|down))\b", _clean(partial), re.I))


def pause_ms(actions: list[Action]) -> int:
    """Silence to wait for: dictation needs longer because people pause mid-sentence."""
    return 600 if any(a.kind == "type" for a in actions) else 300


def is_incomplete(text: str) -> bool:
    low = _clean(text).lower()
    return bool(re.fullmatch(rf"{_VERBS}(?: (?:on|to|the|on the|to the))?", low)) and low not in _FIXED and low not in _STOPS \
        or bool(re.search(r"\b(and|then|the|to|a|an|on|in|with|of|for|from|my|your|or|but|is|are)$", low)) and not re.match(r"(type|write)\b", low)


def finish_ms(text: str) -> int:
    """Silence that ends a request, judged from the rough local transcript."""
    if is_incomplete(text):
        return 1200
    return 1000 if re.match(r"(type|write|enter|dictate)\b", _clean(text), re.I) else 600


def parse_number(text: str) -> int | None:
    low = re.sub(r"^(number|click|label|option)\s+", "", _clean(text).lower())
    if low.isdigit() and 1 <= int(low) <= 9:
        return int(low)
    n = _NUMBERS.get(low)
    return n if n else None


def parse_yes_no(text: str) -> bool | None:
    low = _clean(text).lower() or text.strip(" .,!?").lower()
    if low in {"yes", "yeah", "yep", "confirm", "do it", "go ahead", "yes do it", "yes please", "sure"}:
        return True
    if low in {"no", "nope", "don't", "do not", "no don't"} | _STOPS:
        return False
    return None
