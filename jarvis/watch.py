"""Noticing when a long job on the laptop finishes, so Jarvis can tell you (or ring your phone).

* Exports: a video or audio file that an editing app is writing (Premiere Pro, Media Encoder,
  After Effects, CapCut, DaVinci Resolve, Filmora...) grows while it exports. When it stops
  growing, the export is done. Jarvis finds the file wherever you save it, by asking Windows which
  files the editing app has open, and also looks in your usual folders.
* Any app: "call me when Blender is done" watches how hard that app works, and says it's done
  once it has been busy and then calms down for a while.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

log = logging.getLogger("jarvis")

MEDIA_EXT = {".mp4", ".mov", ".mxf", ".avi", ".mkv", ".m4v", ".webm", ".wmv", ".mpg", ".mpeg",
             ".m2ts", ".ts", ".gif", ".wav", ".mp3", ".aac", ".m4a", ".aiff", ".prores"}
EDITORS = ("adobe premiere pro", "premiere", "adobe media encoder", "afterfx", "after effects",
           "capcut", "resolve", "davinci", "filmora", "vegas", "shotcut", "kdenlive", "handbrake",
           "clipchamp", "obs64", "obs", "audition", "ffmpeg", "veed", "vn")
# working files the editing apps keep writing on their own, which are never your export
SKIP_PARTS = ("video previews", "audio previews", "media cache", "auto-save", "autosave", "\\appdata\\",
              "/appdata/", "\\temp\\", "/temp/", "\\tmp\\", "conformed audio", "peak files", "proxies",
              "\\cache", "/cache", "rendered", "capcut drafts", "\\drafts\\", "$recycle.bin")
PARTIAL_EXT = {".crdownload", ".part", ".tmp", ".download", ".partial"}


def is_media(path: str) -> bool:
    p = path.lower()
    if any(part in p for part in SKIP_PARTS):
        return False
    ext = os.path.splitext(p)[1]
    return ext in MEDIA_EXT


def nice_name(path: str) -> str:
    stem = Path(path.replace("\\", "/")).stem
    stem = stem.replace("_", " ").replace("-", " ").strip()
    return stem[:60] or "your video"


class ExportTracker:
    """Pure logic, fed with {path: size} every few seconds.

    A file counts as an export once it has grown between two looks, or appears new after we
    started. It is finished when it has stopped growing for `settle` seconds and is not empty.
    """

    def __init__(self, settle: float = 15.0, min_export: float = 6.0) -> None:
        self.settle = settle
        self.min_export = min_export
        self.files: dict[str, dict] = {}
        self.started = False

    def update(self, sizes: dict[str, int], now: float) -> list[str]:
        done = []
        first = not self.started
        self.started = True
        for path, size in sizes.items():
            f = self.files.get(path)
            if f is None:
                self.files[path] = {"size": size, "grew": False, "since": now, "last_grow": now,
                                    "new": not first, "reported": False}
                continue
            if size > f["size"]:
                if not f["grew"]:
                    f["since"] = min(f["since"], now)
                f["grew"] = True
                f["last_grow"] = now
                f["reported"] = False
            elif size < f["size"]:            # rewritten from the start
                f["grew"], f["since"], f["last_grow"], f["reported"] = True, now, now, False
            f["size"] = size
        for path, f in list(self.files.items()):
            if path not in sizes:             # gone, closed or out of the folders we look in
                if not f["grew"] and not f["new"]:
                    del self.files[path]
                continue
            if f["reported"] or f["size"] <= 0:
                continue
            exporting = f["grew"] or f["new"]
            if exporting and now - f["last_grow"] >= self.settle and \
                    (f["last_grow"] - f["since"] >= self.min_export or f["new"]):
                f["reported"] = True
                f["grew"] = False
                f["new"] = False
                done.append(path)
        # forget files we've finished with and that went away
        for path in [p for p, f in self.files.items() if p not in sizes and f["reported"]]:
            del self.files[path]
        return done

    def busy(self) -> list[str]:
        return [p for p, f in self.files.items() if f["grew"] and not f["reported"]]


def editor_processes():
    import psutil

    for p in psutil.process_iter(["name"]):
        name = (p.info.get("name") or "").lower()
        if any(name.startswith(e) or e in name for e in EDITORS if len(e) > 3) or name in ("vn.exe", "obs.exe"):
            yield p


def files_open_by_editors() -> dict[str, int]:
    sizes: dict[str, int] = {}
    try:
        procs = list(editor_processes())
    except Exception:
        return sizes
    for proc in procs:
        try:
            for f in proc.open_files():
                if is_media(f.path):
                    try:
                        sizes[f.path] = os.path.getsize(f.path)
                    except OSError:
                        pass
        except Exception:
            continue
    return sizes


def recent_media_in(folders, since_seconds: float = 900.0, max_depth: int = 2) -> dict[str, int]:
    """Media files changed in the last few minutes in these folders (not too deep, to stay quick)."""
    sizes: dict[str, int] = {}
    now = time.time()
    for folder in folders:
        root = Path(folder)
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).parts) - base_depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in ("node_modules",)]
            for name in filenames:
                path = os.path.join(dirpath, name)
                if not is_media(path):
                    continue
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if now - st.st_mtime <= since_seconds:
                    sizes[path] = st.st_size
    return sizes


class ExportWatcher:
    """Looks every few seconds; calls on_done(path) for each finished export."""

    def __init__(self, folders, on_done, settle: float = 15.0) -> None:
        self.folders = list(folders)
        self.on_done = on_done
        self.tracker = ExportTracker(settle=settle)
        self.editors_open = False

    def look(self) -> dict[str, int]:
        sizes = files_open_by_editors()
        sizes.update({p: s for p, s in recent_media_in(self.folders).items() if p not in sizes})
        return sizes

    def poll(self, now: float | None = None) -> list[str]:
        now = time.monotonic() if now is None else now
        try:
            self.editors_open = any(True for _ in editor_processes())
        except Exception:
            self.editors_open = False
        sizes = self.look()
        done = self.tracker.update(sizes, now)
        for path in done:
            log.info("export finished: %s", path)
            try:
                self.on_done(path)
            except Exception:
                log.exception("export alert failed")
        return done


class AppWatcher:
    """Done when an app has been busy and then stays calm (or closes)."""

    def __init__(self, word: str, busy_cpu: float = 15.0, calm_cpu: float = 4.0, calm_for: float = 30.0) -> None:
        self.word = word.lower().strip()
        self.busy_cpu = busy_cpu
        self.calm_cpu = calm_cpu
        self.calm_for = calm_for
        self.was_busy = False
        self.calm_since: float | None = None
        self.seen = False

    def find(self):
        import psutil

        out = []
        for p in psutil.process_iter(["name"]):
            name = (p.info.get("name") or "").lower().replace(".exe", "")
            if self.word.replace(" ", "") in name.replace(" ", ""):
                out.append(p)
        return out

    def cpu(self) -> float | None:
        procs = self.find()
        if not procs:
            return None
        total = 0.0
        for p in procs:
            try:
                total += p.cpu_percent(interval=None)
            except Exception:
                pass
        return total

    def step(self, cpu: float | None, now: float) -> bool:
        """True once, when the job is done."""
        if cpu is None:                       # closed
            return self.seen and self.was_busy
        self.seen = True
        if cpu >= self.busy_cpu:
            self.was_busy = True
            self.calm_since = None
            return False
        if self.was_busy and cpu <= self.calm_cpu:
            if self.calm_since is None:
                self.calm_since = now
            return now - self.calm_since >= self.calm_for
        self.calm_since = None if cpu > self.calm_cpu else self.calm_since
        return False
