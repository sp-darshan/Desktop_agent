"""Always-fresh index of the clickable things in the active window (Windows UI Automation)."""
from __future__ import annotations

import ctypes
import itertools
import os
import re
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from rapidfuzz import fuzz

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.GetForegroundWindow.restype = wintypes.HWND
_u32.WindowFromPoint.argtypes, _u32.WindowFromPoint.restype = [wintypes.POINT], wintypes.HWND
_u32.GetAncestor.argtypes, _u32.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
_u32.GetWindow.argtypes, _u32.GetWindow.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
_u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
_ENUM = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

_TYPES = {50000: "button", 50005: "link", 50011: "menu item", 50019: "tab", 50007: "list item", 50024: "tree item",
          50004: "input", 50003: "dropdown", 50002: "checkbox", 50013: "radio", 50031: "split button",
          50029: "cell", 50015: "slider"}
_POPUPS = {"#32768", "Microsoft.UI.Content.PopupWindowSiteBridge", "Xaml_WindowedPopupClass"}
_RUNTIME_ID, _RECT, _TYPE, _NAME, _ENABLED, _OFFSCREEN, _PASSWORD = 30000, 30001, 30003, 30005, 30010, 30022, 30019
_VALUE_PATTERN = 10002


def window_title(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _u32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def window_class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    _u32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def window_pid(hwnd) -> int:
    pid = wintypes.DWORD()
    _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def process_name(hwnd) -> str:
    h = _k32.OpenProcess(0x1000, False, window_pid(hwnd))
    if not h:
        return ""
    try:
        buf, n = ctypes.create_unicode_buffer(512), wintypes.DWORD(512)
        return os.path.basename(buf.value) if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) else ""
    finally:
        _k32.CloseHandle(h)


def top_windows() -> list[int]:
    """Visible top-level windows, front to back."""
    out: list[int] = []

    @_ENUM
    def cb(h, _):
        if _u32.IsWindowVisible(h):
            out.append(h)
        return True

    _u32.EnumWindows(cb, 0)
    return out


def root_window_at(x: int, y: int) -> int | None:
    h = _u32.WindowFromPoint(wintypes.POINT(x, y))
    return _u32.GetAncestor(h, 2) if h else None


@dataclass(frozen=True)
class Element:
    id: int
    kind: str
    name: str
    rect: tuple[int, int, int, int]
    hwnd: int
    ref: Any = None

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.rect
        return (l + r) // 2, (t + b) // 2


@dataclass(frozen=True)
class Snapshot:
    hwnd: int = 0
    title: str = ""
    process: str = ""
    elements: tuple[Element, ...] = ()
    generation: int = 0


class IdBook:
    """Hands out element IDs. The same control keeps its ID; an ID is never reused."""

    def __init__(self) -> None:
        self._next = itertools.count(1)
        self._ids: dict[tuple, int] = {}

    def assign(self, keys: list[tuple]) -> list[int]:
        self._ids = {k: self._ids[k] if k in self._ids else next(self._next) for k in dict.fromkeys(keys)}
        return [self._ids[k] for k in keys]


def _norm(s: str) -> str:
    s = re.sub(r"\(.*?\)|\b(?:ctrl|alt|shift)\+\S+", " ", s.lower())
    return " ".join(re.findall(r"[^\W_]+", s))


def score(spoken: str, name: str) -> float:
    a, b = _norm(spoken), _norm(name)
    if not a or not b:
        return 0
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return 100
    if f" {b} ".startswith(f" {a} "):
        return 90 + 5 * len(a) / len(b)
    if f" {a} " in f" {b} ":
        return 82 + 8 * len(a) / len(b)
    r = fuzz.ratio(a.replace(" ", ""), b.replace(" ", ""))
    return r * 0.95 if len(a) > 3 else 0  # short words match far too easily


def find(spoken: str, elements) -> list[Element]:
    """[] = nothing, one = clear winner, several = ambiguous."""
    ranked = sorted(((score(spoken, e.name), e) for e in elements), key=lambda p: -p[0])
    if not ranked or ranked[0][0] < 80:
        return []
    best = ranked[0][0]
    # An exact name beats every partial match.
    pool = [e for s, e in ranked if s >= 80 and (s == 100 if best == 100 else s >= best - 6)]
    out: list[Element] = []
    for e in pool:
        # A list item and the link inside it are the same thing to the user.
        cx, cy = e.center
        same = next((o for o in out if o.rect[0] <= cx <= o.rect[2] and o.rect[1] <= cy <= o.rect[3]
                     or e.rect[0] <= o.center[0] <= e.rect[2] and e.rect[1] <= o.center[1] <= e.rect[3]), None)
        if same is None:
            out.append(e)
        elif (e.rect[2] - e.rect[0]) * (e.rect[3] - e.rect[1]) < (same.rect[2] - same.rect[0]) * (same.rect[3] - same.rect[1]):
            out[out.index(same)] = e
    return out


class Automation:
    """Per-thread UI Automation client. All threads join one COM apartment, so elements can be shared."""

    _tls = threading.local()

    @classmethod
    def get(cls) -> "Automation":
        if not hasattr(cls._tls, "it"):
            cls._tls.it = cls()
        return cls._tls.it

    def __init__(self) -> None:
        sys.coinit_flags = 0  # multithreaded; must be set before comtypes is first imported
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitializeEx(0)
        except OSError:
            pass
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as U
        self.U = U
        self.api = comtypes.client.CreateObject(U.CUIAutomation8, interface=U.IUIAutomation2)
        self.api.ConnectionTimeout, self.api.TransactionTimeout = 2000, 4000
        cond = None
        for t in _TYPES:
            c = self.api.CreatePropertyCondition(_TYPE, t)
            cond = c if cond is None else self.api.CreateOrCondition(cond, c)
        for prop, val in ((_OFFSCREEN, False), (_ENABLED, True)):
            cond = self.api.CreateAndCondition(cond, self.api.CreatePropertyCondition(prop, val))
        self.cond = cond
        self.cache = self.api.CreateCacheRequest()
        for p in (_RUNTIME_ID, _RECT, _TYPE, _NAME):
            self.cache.AddProperty(p)

    def scan(self, hwnd: int) -> list[tuple]:
        found = self.api.ElementFromHandle(hwnd).FindAllBuildCache(self.U.TreeScope_Descendants, self.cond, self.cache)
        out = []
        for i in range(found.Length):
            e = found.GetElement(i)
            r = e.CachedBoundingRectangle
            kind = _TYPES.get(e.CachedControlType, "item")
            name = " ".join((e.CachedName or "").split())[:80]
            if r.right - r.left < 4 or r.bottom - r.top < 4 or not name and kind not in ("input", "dropdown"):
                continue
            rid = tuple(e.GetCachedPropertyValue(_RUNTIME_ID) or (hwnd, i))
            out.append((kind, name, (r.left, r.top, r.right, r.bottom), hwnd, e, rid))
        return out

    def focused(self) -> tuple[str, str | None]:
        """(name of the focused control, its text or None if unreadable). Never reads password fields."""
        try:
            e = self.api.GetFocusedElement()
            name = e.CurrentName or ""
            # Only real text controls: some buttons also report an (empty) value.
            if e.CurrentIsPassword or e.CurrentControlType not in (50004, 50003, 50030):
                return name, None
            try:
                p = e.GetCurrentPattern(_VALUE_PATTERN)
                return name, p.QueryInterface(self.U.IUIAutomationValuePattern).CurrentValue if p else None
            except Exception:
                return name, None
        except Exception:
            return "", None

    def focused_rect(self) -> tuple[int, int, int, int]:
        try:
            r = self.api.GetFocusedElement().CurrentBoundingRectangle
            return r.left, r.top, r.right, r.bottom
        except Exception:
            return 0, 0, 0, 0

    def name_at(self, x: int, y: int) -> str:
        """Names of the control under a point and its nearest parents, for the safety check."""
        names = []
        try:
            e, walk = self.api.ElementFromPoint(self.U.tagPOINT(x, y)), self.api.ControlViewWalker
            for _ in range(3):
                if not e or e.CurrentControlType in (50032, 50033, 50030, 50026):  # window, pane, document, group
                    break
                names.append((e.CurrentName or "")[:80])
                e = walk.GetParentElement(e)
        except Exception:
            pass
        return " ".join(filter(None, names))


class UIIndex:
    def __init__(self) -> None:
        self.snapshot = Snapshot()
        self._dirty = threading.Event()
        self._stop = threading.Event()
        self._fresh = threading.Condition()
        self._book = IdBook()

    def start(self) -> None:
        threading.Thread(target=self._run, name="ui-index", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()

    def refresh(self, timeout: float = 1.0) -> Snapshot:
        """Wait for a scan that started after this call."""
        with self._fresh:
            # +2: a scan already under way may predate the caller's action.
            want = self.snapshot.generation + (2 if self._scanning else 1)
            self._dirty.set()
            self._fresh.wait_for(lambda: self.snapshot.generation >= want, timeout)
        return self.snapshot

    _scanning = False

    def get(self, element_id: int) -> Element | None:
        return next((e for e in self.snapshot.elements if e.id == element_id), None)

    def _run(self) -> None:
        uia, me = Automation.get(), os.getpid()
        seen, last, cost = None, 0.0, 0.0
        while not self._stop.is_set():
            asked = self._dirty.wait(0.12)
            hwnd = _u32.GetForegroundWindow()
            if hwnd and window_pid(hwnd) != me:
                key = (hwnd, window_title(hwnd))
                # Slow windows are rescanned less often so we never hog the app.
                if asked or key != seen or time.monotonic() - last > max(1.5, cost * 8):
                    with self._fresh:
                        self._dirty.clear()
                        self._scanning = True
                    t = time.monotonic()
                    snap = self._scan(uia, hwnd, key[1])
                    seen, last = key, time.monotonic()
                    cost = last - t
                    with self._fresh:
                        self._scanning = False
                        self.snapshot = snap
                        self._fresh.notify_all()
                    continue
            if asked:
                time.sleep(0.05)

    def _scan(self, uia: Automation, hwnd: int, title: str) -> Snapshot:
        raw: list[tuple] = []
        pid = window_pid(hwnd)
        popups = [h for h in top_windows() if h != hwnd and window_pid(h) == pid
                  and (window_class(h) in _POPUPS or _u32.GetWindow(h, 4) == hwnd)]
        for h in popups[:4] + [hwnd]:
            try:
                raw += uia.scan(h)
            except Exception:
                continue  # window closed mid-scan or does not answer
        # Name and kind are part of the key: recycled list rows must get a new ID.
        ids = self._book.assign([(r[3], r[5], r[0], r[1]) for r in raw])
        return Snapshot(hwnd, title, process_name(hwnd),
                        tuple(Element(i, *r[:5]) for i, r in zip(ids, raw)), self.snapshot.generation + 1)
