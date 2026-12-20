import time
import threading
import pyautogui
from pynput import keyboard

pyautogui.FAILSAFE = True  # Moving mouse to top-left corner also aborts
SCREEN_W, SCREEN_H = pyautogui.size()

# Shared kill-switch flag
ABORT_EVENT = threading.Event()
_last_esc_time = 0.0


def _on_press(key):
    global _last_esc_time
    if key == keyboard.Key.esc:
        now = time.time()
        if now - _last_esc_time < 0.5:
            print("\n[KILL-SWITCH] Double-Esc detected. Halting agent actions.")
            ABORT_EVENT.set()
        _last_esc_time = now


def start_kill_switch():
    listener = keyboard.Listener(on_press=_on_press, daemon=True)
    listener.start()
    return listener


def _to_pixels(x_norm: int, y_norm: int) -> tuple[int, int]:
    x = int(max(0, min(1000, x_norm)) / 1000 * SCREEN_W)
    y = int(max(0, min(1000, y_norm)) / 1000 * SCREEN_H)
    return x, y


def click_at(x: int, y: int, button: str = "left", clicks: int = 1) -> str:
    """Click at normalized coordinates (0-1000)."""
    if ABORT_EVENT.is_set():
        return "Aborted by user kill-switch."
    px, py = _to_pixels(x, y)
    pyautogui.moveTo(px, py, duration=0.15)
    pyautogui.click(px, py, button=button, clicks=clicks)
    return f"Clicked {button} ({clicks}x) at ({px}, {py})."


def type_text(text: str, press_enter: bool = False) -> str:
    """Type text at the current cursor focus."""
    if ABORT_EVENT.is_set():
        return "Aborted by user kill-switch."
    pyautogui.write(text, interval=0.02)
    if press_enter:
        pyautogui.press("enter")
    return f"Typed text ({len(text)} chars)."


def press_hotkey(keys: list[str]) -> str:
    """Press a keyboard shortcut like ['ctrl', 'c'] or ['alt', 'tab']."""
    if ABORT_EVENT.is_set():
        return "Aborted by user kill-switch."
    pyautogui.hotkey(*keys)
    return f"Pressed hotkey: {'+'.join(keys)}."


def scroll_screen(amount: int) -> str:
    """Scroll vertically (positive = up, negative = down)."""
    if ABORT_EVENT.is_set():
        return "Aborted by user kill-switch."
    pyautogui.scroll(amount)
    return f"Scrolled by {amount}."