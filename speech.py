"""Local streaming speech recognition: microphone in, partial and final text out."""
from __future__ import annotations

import queue
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import requests

from commands import finish_ms, parse

RATE, BLOCK = 16000, 800  # 50 ms
MODELS = Path(__file__).parent / "models"
_HF = "https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-en-kroko-2025-08-06/resolve/main/"
_FILES = {f"kroko-en/{f}": _HF + f for f in ("tokens.txt", "encoder.onnx", "decoder.onnx", "joiner.onnx")}
_FILES["silero_vad.onnx"] = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
PAUSES_MS = (200, 300, 600, 1000, 1200)  # silences at which we check whether the request is finished
MAX_SECONDS = 25


def ensure_models() -> None:
    for name, url in _FILES.items():
        path = MODELS / name
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"[SPEECH] Downloading {name} (first run only)...")
        part = path.with_suffix(".part")
        with requests.get(url, stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
        part.replace(path)


def _pcm(audio: np.ndarray) -> bytes:
    return (audio * 32767).clip(-32768, 32767).astype(np.int16).tobytes()


class Speech:
    """Callbacks run on the speech thread and must return quickly.

    on_partial(text)            words so far, while speaking
    on_pause(text, ms) -> bool  short silence; return True if the utterance was handled
    on_audio(speech, block, all)  each 50 ms of an utterance; all() returns everything so far. PCM16 bytes
    on_final(text, pcm16)       long silence and nobody handled it
    on_drop()                   it was only noise
    """

    def __init__(self, on_partial, on_pause, on_final, on_audio=lambda *a: None, on_drop=lambda: None) -> None:
        import sherpa_onnx
        ensure_models()
        d = MODELS / "kroko-en"
        self._rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(d / "tokens.txt"), encoder=str(d / "encoder.onnx"), decoder=str(d / "decoder.onnx"),
            joiner=str(d / "joiner.onnx"), num_threads=2)
        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(MODELS / "silero_vad.onnx")
        cfg.silero_vad.threshold = 0.5
        cfg.silero_vad.min_silence_duration = 0.1  # we count longer silences ourselves
        cfg.silero_vad.min_speech_duration = 0.1
        cfg.sample_rate = RATE
        self._vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
        self.on_audio, self.on_drop = on_audio, on_drop
        self.on_partial, self.on_pause, self.on_final = on_partial, on_pause, on_final
        self.muted = False
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._pre: deque = deque(maxlen=8)  # 400 ms before speech was detected
        self._reset()

    def _reset(self) -> None:
        self._audio: list[np.ndarray] = []
        self._stream = None
        self._silence = 0
        self._voiced = 0  # blocks with speech in them

    @property
    def is_speech(self) -> bool:
        """Long enough to be words even if the local model made nothing of them (it misses some names)."""
        return self._voiced >= 7

    def _feed(self, stream, audio) -> str:
        stream.accept_waveform(RATE, audio)
        while self._rec.is_ready(stream):
            self._rec.decode_stream(stream)
        return self._rec.get_result(stream).strip()

    def _decode(self, lead: int) -> str:
        """Re-decode the utterance with padding. The live stream holds back the last word for up to 1.5 s."""
        pad = np.zeros(RATE * 3 // 2, np.float32)
        return self._feed(self._rec.create_stream(), np.concatenate([np.zeros(lead, np.float32), *self._audio, pad]))

    def _transcribe(self) -> str:
        # Leading silence changes how short phrases are heard: without it is better overall, but each
        # way misses different ones. Take the second hearing only if it is a direct command.
        text = self._decode(0)
        if text and parse(text) is None and len(self._audio) * BLOCK < 4 * RATE:
            other = self._decode(4800)
            if parse(other):
                return other
        return text

    def process(self, block: np.ndarray) -> None:
        self._vad.accept_waveform(block)
        talking = self._vad.is_speech_detected()
        while not self._vad.empty():
            self._vad.pop()
        if self._stream is None:
            if not talking:
                self._pre.append(block)
                return
            self._stream = self._rec.create_stream()
            self._audio = [*self._pre, block]
            self._pre.clear()
            self._feed(self._stream, np.concatenate(self._audio))
            return
        self._audio.append(block)
        text = self._feed(self._stream, block)
        if text:
            self.on_partial(text)
        self._voiced += talking
        self.on_audio(text or self.is_speech, _pcm(block), lambda: _pcm(np.concatenate(self._audio)))
        self._silence = 0 if talking else self._silence + 50
        too_long = len(self._audio) * BLOCK > MAX_SECONDS * RATE
        # VAD itself adds ~100 ms before it reports silence.
        quiet = self._silence + 100
        if quiet in PAUSES_MS or too_long:
            full = self._transcribe()
            if not full and not self.is_speech:
                if self._silence >= 200:
                    self._reset()  # a cough or a click
                    self.on_drop()
                return
            if self.on_pause(full, quiet):
                self._reset()
            elif too_long or quiet >= finish_ms(full):
                pcm = _pcm(np.concatenate(self._audio))
                self._reset()
                self.on_final(full, pcm)

    def start(self) -> None:
        threading.Thread(target=self._run, name="speech", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        import sounddevice as sd

        def cb(indata, frames, t, status):
            self._q.put(indata[:, 0].copy())

        try:
            with sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK, callback=cb):
                while not self._stop.is_set():
                    try:
                        block = self._q.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    if self.muted:
                        if self._stream is not None:
                            self._reset()
                            self.on_drop()
                        self._pre.clear()
                        continue
                    try:
                        self.process(block)
                    except Exception as e:
                        print(f"[SPEECH] {type(e).__name__}: {e}")
                        self._reset()
        except Exception as e:
            print(f"[SPEECH] Microphone unavailable: {e}")


def _voice_check(record: bool) -> None:
    """Say commands, see what was heard and how long it took. Nothing is executed or sent anywhere."""
    import wave
    from commands import parse_instant, pause_ms

    folder = Path(__file__).parent / "logs" / "voice"
    shown = [""]

    def live(text):
        if text != shown[0]:
            print("\r  ... " + text[-90:].ljust(max(0, len(shown[0]) - len(text)) + len(text[-90:])), end="", flush=True)
            shown[0] = text

    def show(text, ms, what):
        print(f"\r{text!r:55} -> {what}   [{ms / 1000:.1f}s after you stopped]", flush=True)
        shown[0] = ""

    def pause(text, ms):
        acts = parse(text)
        if acts and (ms >= pause_ms(acts) or len(acts) == 1 and parse_instant(text)):
            show(text, ms, " + ".join(a.describe() for a in acts))
            return not record  # keep listening so the recording is complete
        return False

    def final(text, pcm):
        if not (record and parse(text)):
            show(text, finish_ms(text), "Gemini")
        if record:
            folder.mkdir(parents=True, exist_ok=True)
            with wave.open(str(folder / f"{time.strftime('%H%M%S')}_{int(time.time() * 1000) % 1000:03}.wav"), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
                w.writeframes(pcm)

    s = Speech(live, pause, final)
    s.start()
    print("Say some commands (nothing will be executed). Ctrl+C to quit." + (f"\nRecording to {folder}" if record else ""))
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        s.stop()


if __name__ == "__main__":
    _voice_check("--record" in sys.argv)
