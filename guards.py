"""Safety rules shared by the local path and Gemini. Pure logic, no side effects."""
from __future__ import annotations

import json
import re

from commands import Action

MAX_STEPS = 12
CLOSES_WINDOW = "[window close button]"  # added to the target when a click would hit a window's X

_RISKY = re.compile(
    r"\b(send|delete|remove|erase|discard|uninstall|format|submit|pay|buy|purchase|checkout|check out|"
    r"place order|order now|transfer|post|publish|tweet|share|unsubscribe|empty recycle bin|shut ?down|restart|"
    r"sign out|log ?out|reset)\b", re.I)
_TERMINALS = {"windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe", "openconsole.exe",
              "wezterm-gui.exe", "alacritty.exe", "mintty.exe", "code.exe", "cursor.exe"}
_CHATS = {"whatsapp.exe", "whatsapp.root.exe", "telegram.exe", "slack.exe", "discord.exe", "ms-teams.exe",
          "teams.exe", "outlook.exe", "olk.exe", "signal.exe"}
_CHAT_TITLES = re.compile(r"\b(gmail|whatsapp|slack|messenger|teams|discord|telegram|instagram|linkedin|outlook|chat)\b", re.I)


def confirmation_reason(action: Action, *, target: str = "", process: str = "", title: str = "",
                        focused: str = "") -> str | None:
    """Why this action needs a spoken yes, or None if it can run immediately."""
    if action.kind == "click":
        label = " ".join(filter(None, (target, action.args.get("name"), action.args.get("target"))))
        if CLOSES_WINDOW in label:
            return "this closes a window"
        if m := _RISKY.search(label):
            return f"this may {m[0].lower()}"
        return None
    if action.kind == "close_window":
        return "this closes a window"
    keys: list[str] = action.args.get("keys", []) if action.kind == "hotkey" else []
    if "delete" in keys:
        return "this may delete something"
    if keys == ["alt", "f4"] or keys == ["ctrl", "shift", "w"]:
        return "this closes a window"
    enters = "enter" in keys or action.kind == "type" and (action.args.get("enter") or "\n" in action.args["text"])
    if enters:
        proc = process.lower()
        editor = proc in ("code.exe", "cursor.exe") and focused and "terminal" not in focused.lower()
        if proc in _TERMINALS and not editor:
            return "Enter may run a command here"
        if proc in _CHATS or _CHAT_TITLES.search(title):
            return "Enter may send a message here"
    if (enters or keys == ["space"]) and (m := _RISKY.search(focused)):
        return f"this may {m[0].lower()}"
    return None


class TaskGuard:
    """Stops one request from looping: a step limit plus a repeat check."""

    def __init__(self, max_steps: int = MAX_STEPS) -> None:
        self.max_steps = max_steps
        self.steps = 0
        self._last = ""
        self._last_changed = True

    @staticmethod
    def _signature(a: Action) -> str:
        args = {k: v for k, v in a.args.items() if k not in ("element", "target")}  # target is free wording
        if el := a.args.get("element"):
            args["id"] = el.id
        return json.dumps([a.kind, args], sort_keys=True)

    def refuse(self, action: Action) -> str | None:
        if self.steps >= self.max_steps:
            return f"Step limit of {self.max_steps} reached. Stop now."
        if self._signature(action) == self._last:
            if not self._last_changed:
                return "Refused: you just did exactly this and it had no visible effect. Try something different or stop."
            if action.kind not in ("scroll", "hotkey", "wait"):
                return "Refused: this was already done. Do not repeat it. If the request is complete, stop."
        return None

    def record(self, action: Action, changed: bool) -> None:
        sig = self._signature(action)
        self.steps += 1
        self._last, self._last_changed = sig, changed
