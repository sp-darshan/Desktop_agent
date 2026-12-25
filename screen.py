"""Screen capture: JPEG frames for Gemini and small thumbnails for before/after checks."""
from __future__ import annotations

import io
import threading

import mss
import numpy as np
from PIL import Image

_tls = threading.local()


def _grab() -> Image.Image:
    if not hasattr(_tls, "sct"):
        _tls.sct = mss.MSS()
    raw = _tls.sct.grab(_tls.sct.monitors[1])
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def jpeg(max_dim: int = 1280, quality: int = 75) -> bytes:
    img = _grab()
    img.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def thumb() -> np.ndarray:
    return np.asarray(_grab().resize((320, 180), Image.Resampling.BOX).convert("L"), dtype=np.int16)


def difference(a: np.ndarray, b: np.ndarray, rect: tuple[int, int, int, int], size: tuple[int, int],
               ignore=()) -> int:
    """Thumbnail pixels that changed inside rect (screen pixels). The rest of the screen is ignored:
    videos, terminals and notifications elsewhere say nothing about our action."""
    h, w = a.shape

    def cut(box, pad=0):
        l, r = (min(w, max(0, round(v * w / size[0]) + p)) for v, p in ((box[0], -pad), (box[2], pad)))
        t, d = (min(h, max(0, round(v * h / size[1]) + p)) for v, p in ((box[1], -pad), (box[3], pad)))
        return slice(t, d), slice(l, r)

    changed = np.abs(a - b) > 10
    for box in ignore:
        changed[cut(box, 2)] = False
    return int(changed[cut(rect)].sum())


CHANGED = 40  # of 57,600 thumbnail pixels: ignores a blinking caret, sees a changed line of text
