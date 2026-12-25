"""Performs one action at a time with the real mouse and keyboard, then checks what happened."""
from __future__ import annotations

import ctypes
import json
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from ctypes import wintypes

import screen
import ui_index
from commands import Action
from guards import CLOSES_WINDOW
from ui_index import Automation, UIIndex, _u32, find, score

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels everywhere, whatever the display scaling
except OSError:
    pass  # already set


class _MOUSE(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _KEY(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSE), ("ki", _KEY)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _UNION)]


_u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_VK = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20,
       "backspace": 0x08, "delete": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
       "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
       **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"}, **{f"f{i}": 0x6F + i for i in range(1, 13)},
       "-": 0xBD, "=": 0xBB, ",": 0xBC, ".": 0xBE, "/": 0xBF, ";": 0xBA, "[": 0xDB, "]": 0xDD, "'": 0xDE, "`": 0xC0, "\\": 0xDC}
_ALIASES = {"control": "ctrl", "escape": "esc", "return": "enter", "windows": "win", "del": "delete", "arrowup": "up",
            "arrowdown": "down", "arrowleft": "left", "arrowright": "right", "page_up": "pageup", "page_down": "pagedown"}
_EXTENDED = {"win", "delete", "insert", "home", "end", "pageup", "pagedown", "left", "up", "right", "down"}


def _send(*items: _INPUT) -> None:
    if _u32.SendInput(len(items), (_INPUT * len(items))(*items), ctypes.sizeof(_INPUT)) != len(items):
        raise RuntimeError("Windows blocked the input (the active window may be running as administrator)")


def _mouse(flags: int, data: int = 0) -> _INPUT:
    return _INPUT(0, _UNION(mi=_MOUSE(0, 0, data & 0xFFFFFFFF, flags, 0, 0)))


def _key(name: str, up: bool = False) -> _INPUT:
    return _INPUT(1, _UNION(ki=_KEY(_VK[name], 0, (2 if up else 0) | (1 if name in _EXTENDED else 0), 0, 0)))


def normalise_keys(keys: list[str]) -> list[str]:
    out = [_ALIASES.get(k.strip().lower(), k.strip().lower()) for k in keys]
    if not out or (bad := [k for k in out if k not in _VK]):
        raise ValueError(f"Unknown key: {', '.join(bad) if out else 'none given'}")
    return out


class _GUI(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD)] + [
        (n, wintypes.HWND) for n in ("active", "focus", "capture", "menu", "move", "caret")] + [("rect", wintypes.RECT)]


_u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


_u32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR, wintypes.UINT,
                                     wintypes.UINT, ctypes.c_void_p]
# These work without anything visible happening, so there is nothing to check.
_SILENT_KEYS = (["ctrl", "a"], ["ctrl", "c"], ["ctrl", "insert"])


def _text_box() -> int | None:
    """The focused control, if it is a standard Windows text box."""
    g = _GUI(ctypes.sizeof(_GUI))
    if _u32.GetGUIThreadInfo(0, ctypes.byref(g)) and g.focus and ui_index.window_class(g.focus).lower().startswith(("richedit", "edit")):
        return g.focus
    return None


def cursor() -> tuple[int, int]:
    p = wintypes.POINT()
    _u32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def screen_size() -> tuple[int, int]:
    return _u32.GetSystemMetrics(0), _u32.GetSystemMetrics(1)


class Cancelled(Exception):
    pass


class Actions:
    def __init__(self, index: UIIndex) -> None:
        self.index = index
        self.cancelled = threading.Event()
        self.last_cursor: tuple[int, int] | None = None  # where we last put the mouse
        self._apps: dict[str, str] = {}
        self._pool = ThreadPoolExecutor(1, "actions")
        threading.Thread(target=self._load_apps, daemon=True).start()

    def submit(self, fn, *args) -> Future:
        """Everything that touches the mouse or keyboard goes through this single queue."""
        return self._pool.submit(fn, *args)

    # -- apps -----------------------------------------------------------------
    def _load_apps(self) -> None:
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json"],
                                 capture_output=True, timeout=30, creationflags=0x08000000).stdout
            self._apps = {a["Name"]: a["AppID"] for a in json.loads(out.decode("utf-8", "replace"))}
        except Exception as e:
            print(f"[APPS] Could not list installed apps: {e}")

    def app_match(self, name: str) -> str | None:
        ranked = sorted(((score(name, a), -len(a), a) for a in self._apps), reverse=True)
        return ranked[0][2] if ranked and ranked[0][0] >= 82 else None

    def window_match(self, name: str) -> int | None:
        best = (0.0, None)
        for h in ui_index.top_windows():
            title = ui_index.window_title(h)
            if title and _u32.GetWindow(h, 4) is None:
                s = max(score(name, title), score(name, ui_index.process_name(h).rsplit(".", 1)[0]))
                if s > best[0]:
                    best = (s, h)
        return best[1] if best[0] >= 82 else None

    # -- doing ----------------------------------------------------------------
    def _check(self) -> None:
        if self.cancelled.is_set():
            raise Cancelled

    def _move(self, x: int, y: int) -> None:
        x0, y0 = cursor()
        for i in range(1, 7):  # about 50 ms: visible, but not a wait
            t = 1 - (1 - i / 6) ** 3
            self.last_cursor = (round(x0 + (x - x0) * t), round(y0 + (y - y0) * t))
            _u32.SetCursorPos(*self.last_cursor)
            time.sleep(0.008)
        self.last_cursor = (x, y)

    def locate(self, a: Action) -> tuple[int, int, str, int | None]:
        """Where a click will land right now: x, y, name, expected window."""
        el = a.args.get("element") or (self.index.get(a.args["id"]) if "id" in a.args else None)
        if "id" in a.args and el is None:
            raise ValueError(f"Element {a.args['id']} is no longer on screen. Use the newest element list.")
        if el is None and a.args.get("name"):
            hits = find(a.args["name"], self.index.refresh().elements)
            if len(hits) != 1:
                raise ValueError(f"{'Several things match' if hits else 'Could not find'} \"{a.args['name']}\"")
            el = hits[0]
        if el is None:
            w, h = screen_size()
            x, y = (min(999, max(0, int(a.args[k]))) for k in ("x", "y"))
            return x * w // 1000, y * h // 1000, a.args.get("target", ""), None
        try:
            r = el.ref.CurrentBoundingRectangle  # it may have moved since the scan
            alive = r.right > r.left and r.bottom > r.top and not el.ref.CurrentIsOffscreen
        except Exception:
            alive = False
        if not alive:
            raise ValueError(f"\"{el.name}\" is no longer on screen")
        return (r.left + r.right) // 2, (r.top + r.bottom) // 2, el.name, el.hwnd

    def _do(self, a: Action) -> None:
        k = a.kind
        if k == "click":
            x, y, name, hwnd = self.locate(a)
            if hwnd and ui_index.root_window_at(x, y) not in (hwnd, _u32.GetAncestor(hwnd, 2)):
                raise ValueError(f"\"{name}\" is covered by another window")
            self._move(x, y)
            self._check()
            down, up = (8, 16) if a.args.get("button") == "right" else (2, 4)
            for _ in range(2 if a.args.get("clicks") == 2 else 1):
                _send(_mouse(down), _mouse(up))
        elif k == "type":
            text = a.args["text"].replace("\r", "")
            if box := _text_box():
                # The new Notepad scrambles fast simulated keys. This call returns only once the text is in,
                # so nothing can overtake it, and Ctrl+Z still works.
                for i in range(0, len(text), 8):
                    self._check()
                    piece = ctypes.create_unicode_buffer(text[i:i + 8].replace("\n", "\r"))
                    if not _u32.SendMessageTimeoutW(box, 0x00C2, 1, piece, 2, 1000, None):  # EM_REPLACESEL
                        raise RuntimeError(f"The text box stopped responding after {i} characters")
                    time.sleep(0.01)
                text = ""
            for i in range(0, len(text), 16):
                self._check()
                batch = []
                for ch in text[i:i + 16]:
                    if ord(ch) > 0xFFFF:  # some apps handle emoji ahead of queued letters: let those land first
                        if batch:
                            _send(*batch)
                        time.sleep(0.06)
                    if ch == "\n":
                        batch += [_key("enter"), _key("enter", True)]
                        continue
                    u = ch.encode("utf-16-le")
                    codes = [int.from_bytes(u[j:j + 2], "little") for j in range(0, len(u), 2)]
                    keys = [_INPUT(1, _UNION(ki=_KEY(0, c, 4 | up, 0, 0))) for up in (0, 2) for c in codes]
                    if ord(ch) > 0xFFFF:
                        _send(*keys)
                        time.sleep(0.06)
                        batch = []
                    else:
                        batch += keys
                if batch:
                    _send(*batch)
                time.sleep(0.008)
            if a.args.get("enter"):
                time.sleep(0.03)
                _send(_key("enter"), _key("enter", True))
        elif k == "move":
            if "dx" in a.args:
                (x, y), (w, h) = cursor(), screen_size()
                self._move(min(w - 1, max(0, x + a.args["dx"])), min(h - 1, max(0, y + a.args["dy"])))
            else:
                self._move(*self.locate(a)[:2])
        elif k == "close_window":
            hwnd = a.args.get("hwnd") or self.window_match(a.args["name"])
            if not hwnd:
                raise ValueError(f"No open window matches \"{a.args['name']}\"")
            _u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE: exactly this window, whichever is in front
        elif k == "hotkey":
            keys = normalise_keys(a.args["keys"])
            try:
                for key in keys:
                    _send(_key(key))
            finally:
                _send(*[_key(key, True) for key in reversed(keys)])
        elif k == "scroll":
            if "x" in a.args and "y" in a.args:
                self._move(*self.locate(a)[:2])
            sign = 1 if a.args["direction"] == "up" else -1
            # Quarter notches, like a touchpad: glides instead of jumping.
            steps = 4 * min(30, max(1, int(a.args.get("amount", 6))))
            for i in range(steps):
                self._check()
                _send(_mouse(0x0800, 30 * sign))
                time.sleep(0.006 if i < steps * 0.7 else 0.012)
        elif k == "open_app":
            app = self.app_match(a.args["name"])
            if not app:
                raise ValueError(f"No installed app matches \"{a.args['name']}\"")
            subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + self._apps[app]])
        elif k == "focus_window":
            hwnd = self.window_match(a.args["name"])
            if not hwnd:
                raise ValueError(f"No open window matches \"{a.args['name']}\"")
            if _u32.IsIconic(hwnd):
                _u32.ShowWindow(hwnd, 9)
            if hwnd != _u32.GetForegroundWindow():
                _send(_key("alt"), _key("alt", True))  # Windows only allows a focus change after input
                _u32.SetForegroundWindow(hwnd)
        elif k == "wait":
            self.cancelled.wait(min(5.0, max(0.1, float(a.args.get("seconds", 1)))))
        else:
            raise ValueError(f"Unknown action {k}")

    # -- checking -------------------------------------------------------------
    def context(self, a: Action) -> dict:
        """What the safety rules need to know, read live. Runs on the action thread."""
        if a.kind == "close_window":
            return {"target": a.args["name"], "process": "", "title": "", "focused": ""}
        hwnd, uia, target = _u32.GetForegroundWindow(), Automation.get(), ""
        if a.kind == "click":
            x, y, name, _ = self.locate(a)
            target = f"{name} {uia.name_at(x, y)}"
            r = wintypes.RECT()
            _u32.GetWindowRect(ui_index.root_window_at(x, y), ctypes.byref(r))
            if r.right - 70 < x <= r.right and r.top <= y < r.top + 60 and "close" in target.lower():
                target += " " + CLOSES_WINDOW
        return {"target": target, "process": ui_index.process_name(hwnd), "title": ui_index.window_title(hwnd),
                "focused": uia.focused()[0]}

    def perform(self, a: Action) -> dict:
        """Do it, then report only what was observed."""
        uia, t0 = Automation.get(), time.perf_counter()

        def look():
            if a.kind == "move":
                return 0, "", "", None, None, None
            h = _u32.GetForegroundWindow()
            return (h, ui_index.window_title(h), *uia.focused(), screen.thumb(), uia.focused_rect())

        try:
            self._check()
            before = look()
            t_input = time.perf_counter()
            self._do(a)
        except Cancelled:
            return {"executed": False, "changed": False, "evidence": "Cancelled by the user. Stop."}
        except Exception as e:
            return {"executed": False, "changed": False, "evidence": str(e)}

        ms = round((time.perf_counter() - t0) * 1000)
        limit = {"open_app": 5.0, "focus_window": 1.5, "close_window": 2.0, "wait": 0}.get(a.kind, 0.9)
        deadline, strong, weak, rescrolled = t_input + ms / 1000 + limit, [], [], False
        while True:
            time.sleep(0.05)
            strong, weak = self._observe(a, before, look())
            if strong or self.cancelled.is_set() or time.perf_counter() >= deadline:
                break
            if a.kind == "scroll" and "x" not in a.args and not rescrolled and time.perf_counter() > deadline - 0.5:
                rescrolled = True  # the mouse was over something that does not scroll: try the window's middle
                r = wintypes.RECT()
                _u32.GetWindowRect(_u32.GetForegroundWindow(), ctypes.byref(r))
                try:
                    self._move((r.left + r.right) // 2, (r.top + r.bottom) // 2)
                    self._do(a)
                except Cancelled:
                    break
                deadline = time.perf_counter() + 0.6
        evidence = "; ".join(strong or [w if a.kind in ("close_window", "type") else w + ", but nothing else visibly changed" for w in weak[:1]]) or "no visible effect"
        self.index.refresh(0.01)  # start a rescan, don't wait for it
        return {"executed": True, "changed": bool(strong), "evidence": evidence,
                "input_ms": ms, "check_ms": round((t_input - t0) * 1000)}

    def _observe(self, a: Action, before: tuple, after: tuple) -> tuple[list[str], list[str]]:
        """(real evidence of an effect, weak hints). A button merely taking focus is only a hint."""
        strong, weak = [], []
        if a.kind == "hotkey" and normalise_keys(a.args["keys"]) in _SILENT_KEYS:
            return ["keys sent (selecting and copying cannot be checked)"], []
        hwnd, title, focus, value, pic, box = after
        if hwnd != before[0]:
            strong.append(f"window \"{title}\" is now in front")
        elif title != before[1]:
            strong.append(f"window title is now \"{title}\"")
        if a.kind == "focus_window" and not strong and hwnd == self.window_match(a.args["name"]):
            strong.append(f"window \"{title}\" is in front")
        if a.kind == "close_window":
            target = a.args.get("hwnd")
            if target and not (_u32.IsWindow(target) and _u32.IsWindowVisible(target)):
                return ["the window is closed"], []
            return [], ["the window is still open (it may be asking to save)"]
        if a.kind == "move":
            return [f"the pointer is at {cursor()}"], []
        if a.kind in ("open_app", "focus_window"):
            return strong, weak
        moved = focus != before[2]
        if moved and focus:
            # Text fields report a value; focusing one is what the click was for.
            (strong if value is not None else weak).append(f"focus is on \"{focus[:60]}\"")
        if not moved and value is not None and value != before[3]:
            if a.kind == "type" and " ".join(a.args["text"].split()) in " ".join(value.split()):
                strong.append("the field contains the typed text")
            elif a.kind == "type":
                weak.append(f"the typed text did not arrive correctly, the field now ends with \"{value[-120:]}\"")
            else:
                strong.append("the field's text changed")
        elif a.kind == "type" and not a.args.get("enter") and value is not None:
            pass  # a readable field that did not change: pixels elsewhere prove nothing
        else:
            r = wintypes.RECT()
            _u32.GetWindowRect(hwnd, ctypes.byref(r))
            # When a plain button takes focus, its outline and the old one's are not an effect.
            el = a.args.get("element") or self.index.get(a.args.get("id"))
            ignore = [box, before[5]] if weak and el and el.kind == "button" else []
            if screen.difference(before[4], pic, (r.left, r.top, r.right, r.bottom), screen_size(), ignore) >= screen.CHANGED:
                strong.append("the window's content changed")
        return strong, weak
