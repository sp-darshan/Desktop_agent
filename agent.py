"""Voice-controlled desktop. Gemini listens and decides; this program acts, checks and keeps it safe."""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from pathlib import Path

from dotenv import load_dotenv

os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.window=false")  # harmless DPI notice: already set in actions.py

load_dotenv(Path(__file__).parent / ".env")

import actions as act  # sets DPI awareness, so it must come before Qt
import commands
import ui_index
from commands import STOP, Action
from guards import TaskGuard, confirmation_reason
from ui_index import UIIndex, find


def describe_screen(*args) -> str:
    from brain import describe_screen as describe  # loaded only when Gemini is used
    return describe(*args)


LOG = Path(__file__).parent / "logs" / "utterances.jsonl"
CONFIRM_SECONDS = 15


class Agent:
    def __init__(self, bridge, index: UIIndex, actions: act.Actions, brain_factory=None) -> None:
        self.bridge, self.index, self.actions = bridge, index, actions
        self._lock = threading.RLock()
        self._epoch = 0          # goes up with every new request or cancel; older work stops itself
        self._busy = False
        self._acting = 0.0       # when this request last did something; 0 = nothing yet
        self._guard = TaskGuard()
        self._fired: Action | None = None
        self._partial = ("", 0.0)
        self._held = ("", 0.0)
        self._question: Future | None = None
        self._labels: tuple[list, list[Action], str] | None = None
        self._last_result = ""
        self._history: deque[str] = deque(maxlen=8)  # so Gemini can resolve "it", "that", "again"
        self.muted = False
        self._carried = b""      # audio of an unfinished earlier part
        self._streaming = 0      # request whose audio is going to Gemini right now
        self._request: tuple = ("", 0.0, [], b"")  # heard, start, steps, audio
        self._log_q: queue.Queue = queue.Queue()
        threading.Thread(target=self._log_writer, daemon=True).start()
        threading.Thread(target=self._watch_mouse, daemon=True).start()
        self.brain = brain_factory(self._gemini_tool, self._gemini_done, self._gemini_state, self._gemini_heard) if brain_factory else None

    # -- display and log --------------------------------------------------------
    def status(self, state: str, text: str, ms: int = 4000) -> None:
        self.bridge.status_signal.emit(state, text, ms)
        print(f"[{state.upper()}] {text}")

    def log(self, **row) -> None:
        self._log_q.put({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **row})

    def _log_writer(self) -> None:
        LOG.parent.mkdir(exist_ok=True)
        while True:
            row = self._log_q.get()
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # -- request lifecycle --------------------------------------------------------
    def _new_request(self, interrupt: bool = True) -> int:
        """interrupt=False lets an action already under way finish, but nothing after it."""
        with self._lock:
            self._epoch += 1
            if interrupt:
                self.actions.cancelled.set()
            if self.brain:
                self.brain.cancel()
            if self._question and not self._question.done():
                self._question.set_result(False)
            self._clear_labels()
            self._guard, self._busy, self._last_result = TaskGuard(), True, ""
            self._acting = 0.0
            return self._epoch

    def cancel(self, why: str) -> None:
        self._new_request()
        self._busy = False
        self._request = ("", 0.0, [], b"")
        self.status("warn", why, 2500)

    def _clear_labels(self) -> None:
        if self._labels:
            self._labels = None
            self.bridge.labels_signal.emit("[]")

    def _watch_mouse(self) -> None:
        """Real mouse movement during a task means the user wants control back."""
        prev, strikes = None, 0
        while True:
            time.sleep(0.05)
            want = self.actions.last_cursor
            if not self._busy or not self._acting or want is None or want != prev:
                prev, strikes = want, 0
                continue
            x, y = act.cursor()
            strikes = strikes + 1 if abs(x - want[0]) + abs(y - want[1]) > 40 else 0
            if strikes >= 3:
                strikes = 0
                if time.monotonic() - self._acting < 1.5:
                    self.cancel("You took the mouse, so I stopped")
                else:  # the work was most likely done already
                    self._new_request()
                    self._busy = False

    # -- one guarded action, used by both paths ------------------------------------
    def execute(self, action: Action, epoch: int) -> dict:
        def stale():
            return {"executed": False, "changed": False, "evidence": "Cancelled by the user. Stop."}

        def begin(fn):
            with self._lock:
                if epoch != self._epoch:
                    return None
                self.actions.cancelled.clear()
            return fn(action)

        if "id" in action.args and (el := self.index.get(action.args["id"])):
            action = Action(action.kind, {**action.args, "name": el.name})  # for messages and the safety check
        if action.kind == "close_window" and "hwnd" not in action.args:
            if not (bound := self._resolve(action)[0]):
                return {"executed": False, "changed": False, "evidence": f"No open window matches \"{action.args['name']}\""}
            action = bound
        guard = self._guard
        if epoch != self._epoch:
            return stale()
        if refusal := guard.refuse(action):
            return {"executed": False, "changed": False, "evidence": refusal}
        try:
            ctx = self.actions.submit(begin, self.actions.context).result()
        except Exception as e:
            guard.record(action, False)
            return {"executed": False, "changed": False, "evidence": str(e)}
        if ctx is None:
            return stale()
        if reason := confirmation_reason(action, **ctx):
            if not self._ask_user(action, reason, epoch):
                return {"executed": False, "changed": False, "evidence": "The user declined or did not answer. Stop."}
            # The screen may have changed while we waited; only do what was agreed to.
            try:
                again = self.actions.submit(begin, self.actions.context).result()
            except Exception as e:
                return {"executed": False, "changed": False, "evidence": str(e)}
            if again is None:
                return stale()
            if any(again[k] != ctx[k] for k in ("target", "process", "focused")):
                return {"executed": False, "changed": False, "evidence": "The screen changed before confirmation. Nothing was done."}
        where = f"  into  {ctx['title']}" if action.kind == "type" and ctx["title"] else ""
        self.status("working", action.describe() + where)
        if not self._acting:
            self.actions.last_cursor = act.cursor()
        self._acting = time.monotonic()
        result = self.actions.submit(begin, self.actions.perform).result()
        if result is None:
            return stale()
        self._acting = time.monotonic()
        guard.record(action, result["changed"])
        self._last_result = f"{action.describe()}: {result['evidence']}"
        self._history.append(f"{time.strftime('%H:%M:%S')} {self._last_result}")
        return result

    def _ask_user(self, action: Action, reason: str, epoch: int) -> bool:
        with self._lock:
            if epoch != self._epoch:
                return False
            self._question = q = Future()
        self.status("ask", f"{action.describe()}? {reason.capitalize()}. Say yes or no", CONFIRM_SECONDS * 1000)
        try:
            return q.result(CONFIRM_SECONDS)
        except TimeoutError:
            return False
        finally:
            self._question = None

    # -- local path ---------------------------------------------------------------
    def _resolve(self, a: Action) -> tuple[Action | None, list]:
        """Bind the first action to something that exists now. (None, []) means we cannot."""
        name = a.args.get("name")
        if a.kind == "open_app" and not self.actions.app_match(name):
            if self.actions.window_match(name):
                return Action("focus_window", a.args), []
            a = Action("click", {"name": name, "button": "left", "clicks": 1})
        elif a.kind == "close_window":
            hwnd = self.actions.window_match(name)
            return (Action("close_window", {"name": ui_index.window_title(hwnd), "hwnd": hwnd}) if hwnd else None), []
        elif a.kind == "focus_window" and not self.actions.window_match(name):
            return (Action("open_app", a.args), []) if self.actions.app_match(name) else (None, [])
        if a.kind not in ("click", "move") or not name:
            return a, []
        hits = find(name, self.index.snapshot.elements)
        if len(hits) == 1:
            return Action(a.kind, {**a.args, "element": hits[0]}), []
        return None, hits[:9]

    def _run_local(self, text: str, plan: list[Action], t0: float) -> bool:
        first, choices = self._resolve(plan[0])
        if first is None and not choices:
            return False
        epoch = self._new_request()
        if first is None:
            w, h = act.screen_size()
            self._labels = (choices, plan, text)
            self._busy = False
            self.bridge.labels_signal.emit(json.dumps(
                [[i + 1, e.rect[0] * 1000 / w, e.center[1] * 1000 / h] for i, e in enumerate(choices)]))
            self.status("ask", f"Which \"{plan[0].args['name']}\"? Say a number", 10000)
            return True
        threading.Thread(target=self._local_plan, args=(text, [first, *plan[1:]], epoch, t0), daemon=True).start()
        return True

    def _local_plan(self, text: str, plan: list[Action], epoch: int, t0: float) -> None:
        results: list[dict] = []
        try:
            self._run_plan(plan, epoch, results)
        except Exception as e:
            self.status("error", f"{type(e).__name__}: {e}")
        finally:
            if epoch == self._epoch:
                self._busy = False
            self.log(path="local", heard=text, total_ms=round((time.perf_counter() - t0) * 1000), results=results)

    def _run_plan(self, plan: list[Action], epoch: int, results: list[dict]) -> None:
        for i, a in enumerate(plan):
            if i and a.kind in ("open_app", "focus_window", "close_window"):
                a = self._resolve(a)[0] or a
            r = self.execute(a, epoch)
            results.append({"action": a.describe(), **r})
            if epoch != self._epoch:
                break
            if not r["executed"]:
                self.status("error", r["evidence"])
                break
            if not r["changed"]:
                self.status("warn", f"{a.describe()}: no visible effect")
                if i + 1 < len(plan):
                    break
            else:
                self.status("ok", f"{a.describe()}: {r['evidence']}", 2500)

    # -- speech callbacks (speech thread) --------------------------------------------
    def on_partial(self, text: str) -> None:
        now = time.monotonic()
        if text != self._partial[0]:
            self._partial = (text, now)
            if not self._question and not self._labels:
                self.bridge.status_signal.emit("listening", text, 3000)  # show words as they are heard
            return
        if self._fired is None and now - self._partial[1] >= 0.15 and (a := commands.parse_instant(text)):
            self._instant(text, a)

    def _instant(self, text: str, a: Action) -> None:
        self._fired = a
        if a == STOP:
            self.cancel("Stopped")
        else:
            self._run_local(text, [a], time.perf_counter())

    def on_pause(self, text: str, silence_ms: int) -> bool:
        handled = self._on_pause(text, silence_ms)
        if handled:
            self._fired, self._partial = None, ("", 0.0)
            self.on_drop()
        return handled

    def on_drop(self) -> None:
        """This utterance needs no answer from Gemini after all."""
        if self._streaming:
            self._streaming = 0
            self.brain.abort()

    def on_audio(self, speech, block: bytes, everything) -> None:
        if self._streaming:
            self.brain.feed(block)
        elif (speech and self.brain and self.brain.connected and not self._question and not self._labels
              and not self._fired and not commands.maybe_instant(self._partial[0])):
            self._start_stream(everything())

    def _start_stream(self, pcm: bytes) -> None:
        _, t0, _, old = self._request
        # They paused, then went on before anything was done: treat both parts as one request.
        unfinished = self._busy and not self._acting and old and time.perf_counter() - t0 < 5
        self._streaming = self._new_request(interrupt=False)
        self._request = ("", time.perf_counter(), [], b"")
        recent = "\n".join(self._history) or "nothing yet"
        self.brain.begin(self._streaming, f"Already done recently (oldest first):\n{recent}\n\n"
                         + describe_screen(self.index.snapshot, act.screen_size()) + self._focus_note())
        self._carried = old + bytes(6400) if unfinished else b""
        self.brain.feed(self._carried + pcm)

    @staticmethod
    def _focus_note() -> str:
        name, value = ui_index.Automation.get().focused()
        if value is None:
            return f"\nKeyboard focus: {name or 'unknown'}"
        shown = "is empty" if not value.strip() else f"contains (end of text): {value[-300:]!r}"
        return f"\nKeyboard focus: text field \"{name}\", which {shown}"

    def _on_pause(self, text: str, ms: int) -> bool:
        t0, patient = time.perf_counter(), ms >= 1200
        if self._question:
            answer = commands.parse_yes_no(text)
            if answer is not None:
                if not self._question.done():
                    self._question.set_result(answer)
                return True
        if self._labels and (n := commands.parse_number(text)):
            choices, plan, original = self._labels
            if n <= len(choices):
                chosen = Action(plan[0].kind, {**plan[0].args, "element": choices[n - 1]})
                epoch = self._new_request()
                threading.Thread(target=self._local_plan, args=(original, [chosen, *plan[1:]], epoch, t0), daemon=True).start()
                return True
        if self.brain and self.brain.connected:
            # Gemini hears better than the local model. Only what must be instant stays local.
            a = commands.parse_instant(text)
            if a is None or self._fired and a != self._fired:
                return False
            if not self._fired:
                self._instant(text, a)
            return True
        held, when = self._held
        if held and time.monotonic() - when < 4:
            text = f"{held} {text}"
        plan = commands.parse(text)
        if self._fired:
            if plan == [self._fired]:
                return True
            if plan and plan[0] == self._fired:
                plan = plan[1:]  # the first part already ran while they were speaking
        if plan is None:
            if patient and commands.is_incomplete(text):
                self._held = (text, time.monotonic())
                self.status("listening", f"{text} ...", 4000)
                return True
            return False
        if ms < 300 and not (len(plan) == 1 and commands.parse_instant(text)) or ms >= 300 and ms < commands.pause_ms(plan):
            return False
        self._held = ("", 0.0)
        if plan == [STOP]:
            self.cancel("Stopped")
            return True
        return self._run_local(text, plan, t0)

    def on_final(self, text: str, pcm: bytes) -> None:
        self._fired, self._partial = None, ("", 0.0)
        held, when = self._held
        self._held = ("", 0.0)
        if not self.brain:
            if not text:
                return
            text = f"{held} {text}" if held and time.monotonic() - when < 6 else text
            self.status("warn", f"Needs Gemini, which is off (--local-only): {text}")
            self.log(path="none", heard=text)
            return
        if not self._streaming:
            if not self.brain.connected:
                self.status("warn", f"Gemini is reconnecting. Please repeat: {text}")
                self.log(path="none", heard=text)
                return
            self._start_stream(pcm)
        epoch, self._streaming = self._streaming, 0
        if epoch != self._epoch:
            self.brain.abort()  # stopped while they were still talking
            return
        self._request = (text, time.perf_counter(), self._request[2], self._carried + pcm)
        self.brain.end()
        self.bridge.status_signal.emit("working", f"{text or 'Listening to that'} ...", 20000)

    # -- Gemini callbacks -----------------------------------------------------------
    def _gemini_tool(self, epoch: int, name: str, args: dict) -> dict:
        from brain import to_action
        try:
            if name == "draw_overlay":
                if epoch != self._epoch:
                    return {"executed": False, "evidence": "Cancelled. Stop."}
                self.bridge.draw_signal.emit(json.dumps(args), 6000)
                return {"executed": True, "evidence": "Drawn. The user can see it; you cannot. Do not redraw it."}
            action = self._snap(to_action(name, args))
        except Exception as e:
            return {"executed": False, "changed": False, "evidence": f"Bad arguments: {e}"}
        thought = round((time.perf_counter() - self.brain.sent_at) * 1000)
        result = self.execute(action, epoch)
        if epoch == self._epoch:
            self._request[2].append({"action": self._last_result.split(": ")[0] if result["executed"] else action.describe(), **result, "gemini_ms": thought, "at_ms": round((time.perf_counter() - self._request[1]) * 1000)})
            if result["changed"] or not result["executed"]:
                return {**result, "screen": describe_screen(self.index.refresh(1.0), act.screen_size())}
        return result

    def _snap(self, a: Action) -> Action:
        """A click by coordinates on something that is in the list: use the real element instead of the guess."""
        if a.kind == "click" and "x" in a.args and (name := a.args["target"].split(" @")[0].strip(" \"'")):
            hits = [e for e in find(name, self.index.snapshot.elements) if ui_index.score(name, e.name) >= 95]
            if len(hits) == 1:
                rest = {k: v for k, v in a.args.items() if k not in ("x", "y")}
                return Action("click", {**rest, "id": hits[0].id})
        return a

    def _gemini_heard(self, epoch: int, text: str) -> None:
        if epoch == self._epoch and text:
            self._request = (text, *self._request[1:])
            if not self._request[2]:
                self.bridge.status_signal.emit("working", text, 20000)

    def _gemini_done(self, epoch: int, said: str) -> None:
        if epoch != self._epoch:
            return
        self._busy = False
        text, t0, steps, _ = self._request
        print(f"[HEARD] {text}")
        worked = [s for s in steps if s["changed"]]
        # Report what was observed, not what the model claims.
        if worked:
            last = steps[-1]
            self.status("ok" if last["changed"] else "warn", f"{len(worked)} of {len(steps)} actions had an effect. Last: {last['evidence']}", 6000)
        elif steps:
            self.status("warn", f"Nothing changed. {steps[-1]['evidence']}", 6000)
        else:
            self.status("listening", "Ignored: not a request" if said.lower().strip(" .") in ("", "ignored") else said, 9000)
        self.log(path="gemini", heard=text, total_ms=round((time.perf_counter() - t0) * 1000), results=steps, said=said)

    def _gemini_state(self, state: str) -> None:
        if not self.muted:
            self.status("listening" if state == "connected" else "warn",
                        "Listening" if state == "connected" else "Listening (Gemini reconnecting)", 0)


def start_hotkeys(on_quit, on_mute):
    """Double-Esc quits, Ctrl+Alt+M mutes. Keys pressed by the agent itself are ignored."""
    from pynput import keyboard
    held, last_esc = set(), [0.0]
    names = {keyboard.Key.ctrl_l: "ctrl", keyboard.Key.ctrl_r: "ctrl", keyboard.Key.alt_l: "alt", keyboard.Key.alt_gr: "alt"}

    def press(key, injected=False):
        if injected:
            return
        if key == keyboard.Key.esc and "esc" not in held:
            held.add("esc")
            if time.monotonic() - last_esc[0] < 0.5:
                on_quit()
            last_esc[0] = time.monotonic()
        if key in names:
            held.add(names[key])
        elif getattr(key, "vk", None) == 0x4D and {"ctrl", "alt"} <= held and "m" not in held:
            held.add("m")
            on_mute()

    def release(key, injected=False):
        if key == keyboard.Key.esc:
            held.discard("esc")
        held.discard(names.get(key, ""))
        if getattr(key, "vk", None) == 0x4D:
            held.discard("m")

    listener = keyboard.Listener(on_press=press, on_release=release, daemon=True)
    listener.start()
    return listener


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--local-only", action="store_true", help="direct commands only; nothing leaves this computer")
    opts = ap.parse_args()
    if not opts.local_only and not os.environ.get("GEMINI_API_KEY"):
        sys.exit("Set GEMINI_API_KEY in .env, or run with --local-only.")

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from overlay import OverlayBridge, ScreenOverlay
    from speech import Speech

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    bridge = OverlayBridge()
    overlay = ScreenOverlay(bridge)
    overlay.show()

    index = UIIndex()
    index.start()
    factory = None
    if not opts.local_only:
        from brain import Brain
        factory = Brain
    agent = Agent(bridge, index, act.Actions(index), factory)
    speech = Speech(agent.on_partial, agent.on_pause, agent.on_final, agent.on_audio, agent.on_drop)

    def mute():
        agent.muted = speech.muted = not agent.muted
        if agent.brain:
            agent.brain.muted = agent.muted
        agent.status("muted" if agent.muted else "listening", "Muted (Ctrl+Alt+M)" if agent.muted else "Listening", 0)

    hotkeys = start_hotkeys(bridge.quit_signal.emit, mute)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    tick = QTimer()  # lets Python notice Ctrl+C while Qt is running
    tick.start(200)
    tick.timeout.connect(lambda: None)

    if agent.brain:
        agent.brain.start()
        print("Your screen, and your voice while you are speaking, are sent to Gemini. Use --local-only to avoid this.")
    speech.start()
    print("Listening. Ctrl+Alt+M mutes, Esc twice quits, moving the mouse stops the current task.")
    app.exec()
    agent.cancel("Quitting")
    speech.stop()
    index.stop()
    hotkeys.stop()
    if agent.brain:
        agent.brain.stop()


if __name__ == "__main__":
    main()
