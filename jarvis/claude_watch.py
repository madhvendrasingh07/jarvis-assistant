"""'Jarvis, look after my work on Claude, I'll be right back.'

Jarvis keeps an eye on the Claude window (the Claude app, or claude.ai in your browser). While Claude
is writing, the window keeps changing. When it stops changing for a while, Claude has finished or is
waiting for your answer. If you're away from the laptop then, Jarvis rings your phone, sends you a
picture of the Claude window with reply buttons, and types the reply you send back into Claude.

What it can't do: see Claude if the laptop is locked or asleep (Jarvis keeps the screen awake while
it watches), or hear your answer on the phone call itself (a CallMeBot call only speaks). Replies come
from the ntfy app or its reply page.
"""
from __future__ import annotations

import io
import logging
import re
import sys
import time

log = logging.getLogger("jarvis")
IS_WINDOWS = sys.platform == "win32"

_SKIP = re.compile(r"jarvis|notepad|explorer|settings|\.py\b|\.txt\b|visual studio code", re.I)


def claude_windows() -> list[tuple[int, str]]:
    """Visible windows that look like Claude: the app ('Claude') or a browser tab ('... - Claude')."""
    if not IS_WINDOWS:
        return []
    import ctypes
    from ctypes import wintypes as wt

    user32 = ctypes.windll.user32
    found: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if looks_like_claude(buf.value):
                    found.append((hwnd, buf.value))
        return True

    user32.EnumWindows(each, 0)
    found.sort(key=lambda w: 0 if w[1].strip().lower() == "claude" else 1)
    return found


def looks_like_claude(title: str) -> bool:
    t = (title or "").strip()
    if not t or _SKIP.search(t):
        return False
    return t.lower() == "claude" or bool(re.search(r"(^|[\s\-|])claude(\s*[-|]|$)", t, re.I))


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not IS_WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes as wt

    r = wt.RECT()
    if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    if r.right - r.left < 50 or r.bottom - r.top < 50:
        return None                                   # minimised
    return r.left, r.top, r.right, r.bottom


def show_window(hwnd: int) -> None:
    if IS_WINDOWS:
        import ctypes

        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)                # SW_RESTORE
        user32.SetForegroundWindow(hwnd)


def grab(hwnd: int):
    """A picture of the Claude window (a PIL image), or None."""
    rect = window_rect(hwnd)
    if rect is None:
        return None
    try:
        from PIL import ImageGrab

        return ImageGrab.grab(bbox=rect, all_screens=True)
    except Exception as exc:
        log.info("couldn't see the Claude window: %s", exc)
        return None


def png_bytes(image, max_width: int = 1100) -> bytes:
    if image is None:
        return b""
    img = image.convert("RGB")
    if img.width > max_width:
        img = img.resize((max_width, int(img.height * max_width / img.width)))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def changed_fraction(a, b) -> float:
    """How much of the window changed between two pictures (0 to 1). Small and grey, so it's quick."""
    if a is None or b is None:
        return 0.0
    from PIL import ImageChops

    size = (160, 100)
    x = a.convert("L").resize(size)
    y = b.convert("L").resize(size)
    diff = ImageChops.difference(x, y).point(lambda v: 255 if v > 18 else 0)
    hist = diff.histogram()
    return hist[255] / float(size[0] * size[1])


def keep_awake(on: bool) -> None:
    """Keeps the screen on while Jarvis watches (it can't see a locked or sleeping screen)."""
    if IS_WINDOWS:
        import ctypes

        flags = 0x80000000 | ((0x00000001 | 0x00000002) if on else 0)   # ES_CONTINUOUS | SYSTEM | DISPLAY
        ctypes.windll.kernel32.SetThreadExecutionState(flags)


class ClaudeMinder:
    """Decides, from how much the window changes, whether Claude is working or waiting for you.

    step() returns "working" when Claude starts writing again, "waiting" once, after Claude has been
    still for `quiet` seconds, and "" otherwise."""

    def __init__(self, quiet: float = 25.0, moving: float = 0.004) -> None:
        self.quiet = quiet
        self.moving = moving
        self.state = "unknown"
        self.last_change: float | None = None
        self.worked = False

    def step(self, frac: float, now: float | None = None) -> str:
        now = time.monotonic() if now is None else now
        if self.last_change is None:
            self.last_change = now
        if frac > self.moving:
            self.last_change = now
            if self.state != "working":
                self.state = "working"
                self.worked = True
                return "working"
            return ""
        wait = self.quiet if self.state == "working" else self.quiet * 2   # unsure at the start: be patient
        if self.state in ("working", "unknown") and now - self.last_change >= wait:
            self.state = "waiting"
            return "waiting"
        return ""


def clean_reply(text: str) -> str:
    """A reply from the phone, made safe to type: one paragraph, no control keys, not too long."""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text or "")
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text[:1500]
