"""
Laptop control for Jarvis: open folders, press keys, type text, and drive
the WhatsApp app step by step.

Everything here is started only by a spoken command from the owner's voice.
Nothing read from a web page or an AI answer is ever turned into an action.
Anything that sends a message waits for a spoken "yes" first (see jarvis.py).
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sys
import time
from pathlib import Path

log = logging.getLogger("jarvis")
IS_WINDOWS = sys.platform.startswith("win")

# ----------------------------------------------------------------- folders ----
HOME = Path(os.environ.get("USERPROFILE") or Path.home())

KNOWN_FOLDERS = {
    "downloads": "Downloads", "download": "Downloads", "documents": "Documents", "document": "Documents",
    "my documents": "Documents", "desktop": "Desktop", "pictures": "Pictures", "photos": "Pictures",
    "music": "Music", "videos": "Videos", "video": "Videos", "home": "", "user": "", "my files": "",
    "screenshots": "Pictures/Screenshots", "jarvis screenshots": "Pictures/Jarvis screenshots",
}
DRIVES = {"c drive": "C:\\", "d drive": "D:\\", "e drive": "E:\\", "f drive": "F:\\",
          "c": "C:\\", "d": "D:\\", "e": "E:\\"}


def _onedrive_variant(rel: str) -> Path | None:
    """Windows often keeps Desktop/Documents/Pictures inside OneDrive."""
    for root in (os.environ.get("OneDrive"), os.environ.get("OneDriveConsumer")):
        if root and rel:
            p = Path(root) / rel
            if p.exists():
                return p
    return None


def find_folder(spoken: str, home: Path | None = None, max_depth: int = 3) -> Path | None:
    """The folder he means by name: a known one (Downloads, C drive) or any folder of his by that name."""
    home = home or HOME
    name = re.sub(r"^(?:my|the)\s+", "", spoken.lower().strip())
    name = re.sub(r"\s+(?:folder|directory)$", "", name).strip()
    if name in DRIVES:
        p = Path(DRIVES[name])
        return p if p.exists() else None
    if name in KNOWN_FOLDERS:
        rel = KNOWN_FOLDERS[name]
        p = home / rel if rel else home
        if p.exists():
            return p
        return _onedrive_variant(rel)
    # any folder with that name under his usual places
    roots = [home / r for r in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music")]
    od = os.environ.get("OneDrive")
    if od:
        roots += [Path(od) / r for r in ("Desktop", "Documents", "Pictures")]
    roots.append(home)
    want = re.sub(r"[^a-z0-9]", "", name)
    if not want:
        return None
    best: tuple[int, Path] | None = None
    for root in roots:
        if not root.exists():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, _ in os.walk(root):
            depth = len(Path(dirpath).parts) - base_depth
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "$")) and d not in
                           ("AppData", "node_modules", "venv", "__pycache__")]
            if depth >= max_depth:
                dirnames[:] = []
            for d in dirnames:
                plain = re.sub(r"[^a-z0-9]", "", d.lower())
                if plain == want:
                    score = 0
                elif plain.startswith(want) or want in plain:
                    score = 1 + abs(len(plain) - len(want))
                else:
                    continue
                if best is None or score < best[0]:
                    best = (score, Path(dirpath) / d)
                    if score == 0:
                        return best[1]
    return best[1] if best else None


# ------------------------------------------------------------- keyboard ----
VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B, "backspace": 0x08,
    "delete": 0x2E, "space": 0x20, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "page up": 0x21, "page down": 0x22, "ctrl": 0x11, "control": 0x11,
    "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B, "f5": 0x74, "f11": 0x7A,
}
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    VK[_c] = ord(_c.upper())

if IS_WINDOWS:
    from ctypes import wintypes

    ULONG_PTR = ctypes.c_size_t

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004


def _send(inputs) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _key(vk: int, up: bool = False):
    i = INPUT(type=1)
    i.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP if up else 0, time=0, dwExtraInfo=0)
    return i


def press(*names: str) -> None:
    """press("ctrl", "f") holds Ctrl and taps F."""
    if not IS_WINDOWS:
        log.info("press %s (not on Windows)", "+".join(names))
        return
    codes = [VK[n] for n in names]
    _send([_key(c) for c in codes] + [_key(c, True) for c in reversed(codes)])
    time.sleep(0.05)


def type_text(text: str) -> None:
    """Types any text, emoji and Hindi included, into the window in front."""
    if not IS_WINDOWS:
        log.info("type %r (not on Windows)", text)
        return
    data = text.encode("utf-16-le")
    units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
    batch = []
    for u in units:
        for up in (False, True):
            i = INPUT(type=1)
            i.u.ki = KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0),
                                time=0, dwExtraInfo=0)
            batch.append(i)
        if len(batch) >= 64:
            _send(batch)
            batch = []
            time.sleep(0.01)
    if batch:
        _send(batch)
    time.sleep(0.05)


# --------------------------------------------------------------- windows ----
def foreground_title() -> str:
    if not IS_WINDOWS:
        return ""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def find_window(title_word: str) -> int | None:
    """The handle of a visible top-level window whose title contains title_word."""
    if not IS_WINDOWS:
        return None
    from ctypes import wintypes as wt

    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if title_word.lower() in buf.value.lower():
                    found.append(hwnd)
                    return False
        return True

    user32.EnumWindows(each, 0)
    return found[0] if found else None


def bring_to_front(title_word: str, wait: float = 10.0) -> bool:
    """Waits for a window (for example WhatsApp starting up) and puts it in front. True if it's in front."""
    if not IS_WINDOWS:
        return False
    user32 = ctypes.windll.user32
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        hwnd = find_window(title_word)
        if hwnd:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)             # SW_RESTORE
            press("alt")                               # Windows lets the app that pressed a key switch windows
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.4)
            if title_word.lower() in foreground_title().lower():
                return True
        time.sleep(0.4)
    return False


def in_front(title_word: str) -> bool:
    return title_word.lower() in foreground_title().lower()


SHORTCUTS = {
    # spoken -> keys
    "new tab": ("ctrl", "t"), "close tab": ("ctrl", "w"), "next tab": ("ctrl", "tab"),
    "reopen tab": ("ctrl", "shift", "t"), "refresh": ("f5",), "reload": ("f5",),
    "copy": ("ctrl", "c"), "copy that": ("ctrl", "c"), "paste": ("ctrl", "v"), "paste it": ("ctrl", "v"),
    "cut": ("ctrl", "x"), "undo": ("ctrl", "z"), "redo": ("ctrl", "y"), "select all": ("ctrl", "a"),
    "save": ("ctrl", "s"), "save it": ("ctrl", "s"), "save the file": ("ctrl", "s"),
    "find": ("ctrl", "f"), "print": ("ctrl", "p"),
    "show desktop": ("win", "d"), "minimise everything": ("win", "d"), "minimize everything": ("win", "d"),
    "switch window": ("alt", "tab"), "switch windows": ("alt", "tab"), "next window": ("alt", "tab"),
    "maximise": ("win", "up"), "maximize": ("win", "up"), "maximise window": ("win", "up"),
    "maximize window": ("win", "up"), "minimise": ("win", "down"), "minimize": ("win", "down"),
    "minimise window": ("win", "down"), "minimize window": ("win", "down"), "full screen": ("f11",),
    "scroll down": ("page down",), "scroll up": ("page up",), "go to top": ("ctrl", "home"),
    "go to bottom": ("ctrl", "end"), "open task manager": ("ctrl", "shift", "escape"),
    "task view": ("win", "tab"), "snipping tool": ("win", "shift", "s"),
}
