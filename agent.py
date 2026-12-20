import asyncio
import io
import os

from dotenv import load_dotenv
load_dotenv()

import mss
import numpy as np
import sounddevice as sd
from PIL import Image
from google import genai
from google.genai import types
import threading
import json

import actions
from overlay import start_overlay_thread
from PIL import Image, ImageDraw

MODEL_ID = "gemini-4-live"
AUDIO_RATE = 16000
AUDIO_CHANNELS = 1
AUDIO_CHUNK = 1600  # 100ms chunks at 16 kHz
SCREEN_FPS = 1.5

SYSTEM_INSTRUCTION = """
You are a real-time desktop co-pilot watching the user's screen and listening to their voice.
- All screen coordinates use a normalized 0-1000 grid (0,0 is top-left; 1000,1000 is bottom-right).
- Use click_at, type_text, press_hotkey, and scroll_screen when asked to take action.
- Before any destructive action (deleting files, sending messages, running terminal commands),
  pause and ask the user for verbal confirmation first.
- Keep spoken responses brief and natural.
- Prefer draw_overlay when guiding the user: use 'box' for buttons/code blocks, 'arrow' to point at something, 
  'freehand' to underline or lasso areas, and 'circle' for small icons. Omit the label unless a short hint adds value.
- Visual self-correction: After calling draw_overlay, look at the next incoming screen frame to check whether your highlight landed accurately on the target. 
  If it is off-center or poorly sized, immediately call draw_overlay again with replace=true to refine it SILENTLY—do not speak, apologize, or mention that you are adjusting it.
"""

# Tool declarations exposed to the Live API
TOOLS = [
    {
        "function_declarations": [
            {
                "name": "click_at",
                "description": "Click on the screen using normalized 0-1000 coordinates.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "x": {"type": "INTEGER", "description": "Normalized X (0-1000)"},
                        "y": {"type": "INTEGER", "description": "Normalized Y (0-1000)"},
                        "button": {"type": "STRING", "enum": ["left", "right"]},
                        "clicks": {"type": "INTEGER", "description": "1 for single, 2 for double"},
                    },
                    "required": ["x", "y"],
                },
            },
            {
                "name": "type_text",
                "description": "Type text into the currently focused input field.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "text": {"type": "STRING"},
                        "press_enter": {"type": "BOOLEAN"},
                    },
                    "required": ["text"],
                },
            },
            {
                "name": "press_hotkey",
                "description": "Press a keyboard shortcut, e.g. ['ctrl', 's'] or ['alt', 'tab'].",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                    },
                    "required": ["keys"],
                },
            },
            {
                "name": "scroll_screen",
                "description": "Scroll vertically. Positive scrolls up, negative scrolls down.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "amount": {"type": "INTEGER"},
                    },
                    "required": ["amount"],
                },
            },
            {
                "name": "draw_overlay",
                "description": (
                    "Draw a glowing visual annotation on screen without clicking. "
                    "Choose the best shape: 'box' (2 corner points [[x1,y1],[x2,y2]]), "
                    "'arrow' (start to target [[x1,y1],[x2,y2]]), "
                    "'freehand' (any list of [[x,y], ...] points for underlines, curves, or lassos), "
                    "or 'circle' (1 center point [[x,y]])."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "shape": {
                            "type": "STRING",
                            "enum": ["box", "arrow", "freehand", "circle"],
                        },
                        "points": {
                            "type": "ARRAY",
                            "description": "List of [x, y] normalized 0-1000 coordinates.",
                            "items": {
                                "type": "ARRAY",
                                "items": {"type": "INTEGER"},
                            },
                        },
                        "radius": {
                            "type": "INTEGER",
                            "description": "Optional pixel radius when shape is 'circle' (default 24).",
                        },
                        "label": {
                            "type": "STRING",
                            "description": "Optional short note. Omit unless adding a helpful hint.",
                        },
                        "replace": {
                            "type": "BOOLEAN",
                            "description": "True (default) replaces the previous overlay; set false only when showing multiple highlights at once.",
                        },
                    },
                    "required": ["shape", "points"],
                },
            },
        ]
    }
]


def execute_tool(name: str, args: dict, overlay_bridge) -> str:
    if name == "click_at":
        return actions.click_at(
            args["x"], args["y"], args.get("button", "left"), args.get("clicks", 1)
        )
    if name == "type_text":
        return actions.type_text(args["text"], args.get("press_enter", False))
    if name == "press_hotkey":
        return actions.press_hotkey(args["keys"])
    if name == "scroll_screen":
        return actions.scroll_screen(args["amount"])
    if name == "draw_overlay":
        overlay_bridge.draw_signal.emit(json.dumps(args), 5000)
        return (
            f"Drew {args.get('shape')} overlay. Inspect the next video frame; "
            "if alignment can be improved, silently call draw_overlay again with replace=true."
        )
    return f"Unknown tool: {name}"


def _add_coord_grid(img: Image.Image) -> Image.Image:
    """Draw a subtle 0-1000 reference grid for the model (invisible to user)."""
    draw = ImageDraw.Draw(img)
    w, h = img.size
    for step in range(100, 1000, 100):
        x = int(step / 1000 * w)
        y = int(step / 1000 * h)
        draw.line([(x, 0), (x, h)], fill=(255, 255, 0), width=1)
        draw.line([(0, y), (w, y)], fill=(255, 255, 0), width=1)
        draw.text((x + 2, 2), str(step), fill=(255, 255, 0))
        draw.text((2, y + 2), str(step), fill=(255, 255, 0))
    return img

async def stream_screen(session):
    """Continuously capture and stream compressed desktop frames."""
    interval = 1.0 / SCREEN_FPS
    with mss.MSS() as sct:
        monitor = sct.monitors[1]  # Primary display
        while not actions.ABORT_EVENT.is_set():
            raw = sct.grab(monitor)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            img.thumbnail((1024, 1024))  # Keep bandwidth & token usage low
            img = _add_coord_grid(img)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=65)
            await session.send_realtime_input(
                video=types.Blob(data=buf.getvalue(), mime_type="image/jpeg")
            )
            await asyncio.sleep(interval)


async def stream_microphone(session):
    """Stream 16 kHz 16-bit PCM microphone audio."""
    mic_queue: asyncio.Queue[bytes] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def _mic_callback(indata, frames, time_info, status):
        loop.call_soon_threadsafe(mic_queue.put_nowait, indata.tobytes())

    with sd.InputStream(
        samplerate=AUDIO_RATE,
        channels=AUDIO_CHANNELS,
        dtype="int16",
        blocksize=AUDIO_CHUNK,
        callback=_mic_callback,
    ):
        while not actions.ABORT_EVENT.is_set():
            chunk = await mic_queue.get()
            await session.send_realtime_input(
                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
            )


async def receive_and_execute(session, overlay_bridge):
    """Play incoming model audio smoothly and execute tool calls across all turns."""
    audio_buffer = bytearray()
    buffer_lock = threading.Lock()

    def _speaker_callback(outdata, frames, time_info, status):
        needed_bytes = frames * 2  # 16-bit PCM = 2 bytes per sample
        with buffer_lock:
            chunk = bytes(audio_buffer[:needed_bytes])
            del audio_buffer[:needed_bytes]

        if chunk:
            arr = np.frombuffer(chunk, dtype=np.int16)
            outdata[: len(arr), 0] = arr
            if len(arr) < frames:
                outdata[len(arr) :, 0] = 0
        else:
            outdata.fill(0)

    with sd.OutputStream(
        samplerate=24000,
        channels=1,
        dtype="int16",
        blocksize=2400,
        callback=_speaker_callback,
    ):
        while not actions.ABORT_EVENT.is_set():
            async for response in session.receive():
                if actions.ABORT_EVENT.is_set():
                    break

                # Clear buffered audio immediately if you interrupt the model
                if response.server_content and response.server_content.interrupted:
                    with buffer_lock:
                        audio_buffer.clear()

                # Append incoming PCM audio bytes to the buffer
                if response.data:
                    with buffer_lock:
                        audio_buffer.extend(response.data)

                # Handle tool calls
                if response.tool_call:
                    fn_responses = []
                    for fc in response.tool_call.function_calls:
                        print(f"[TOOL] {fc.name}({fc.args})")
                        result = execute_tool(fc.name, dict(fc.args), overlay_bridge)
                        fn_responses.append(
                            types.FunctionResponse(
                                id=fc.id, name=fc.name, response={"result": result}
                            )
                        )
                    await session.send_tool_response(function_responses=fn_responses)

async def main():
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("Set GEMINI_API_KEY before running.")

    actions.start_kill_switch()
    overlay_bridge = start_overlay_thread()

    # Live API requires v1beta pinned at the client level
    client = genai.Client(http_options={"api_version": "v1beta"})
    config = {
        "response_modalities": ["AUDIO"],
        "system_instruction": SYSTEM_INSTRUCTION,
        "tools": TOOLS,
    }

    print("Connecting to Live API... Press Esc twice at any time to stop.")
    async with client.aio.live.connect(model=MODEL_ID, config=config) as session:
        print("Agent is live! Speak normally to control or annotate your screen.")
        await asyncio.gather(
            stream_screen(session),
            stream_microphone(session),
            receive_and_execute(session, overlay_bridge),
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")