"""The laptop health scan: Jarvis looks through the laptop and tells you what is slowing it down.

It looks at your folders and files, the installed apps and games, what starts with Windows, the
temporary files and caches, which apps haven't been opened in a long time, Microsoft Defender
(the antivirus built into Windows), the memory, the disk and the power plan. While it works a
scanning animation shows what it's looking at.

Looking changes nothing. Every fix is only a suggestion until you say yes to that one item (or
press its button): nothing is deleted, uninstalled or changed by the scan itself.
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("jarvis")
IS_WINDOWS = sys.platform == "win32"
DAY = 86400.0

PHASES = ["Folders and files", "Apps", "Games", "Start-up apps", "Temporary files and caches",
          "Apps you don't use", "Virus protection", "Memory, disk and power"]

GAME_WORDS = re.compile(r"\b(steam|epic games|riot|valorant|league of legends|minecraft|roblox|fortnite|gta|grand theft"
                        r"|call of duty|battlefield|counter-strike|cs2|dota|apex|pubg|genshin|ubisoft|ea app|origin"
                        r"|battle\.net|xbox|rockstar|forza|need for speed|fifa|ea sports fc|asphalt|valve|game)\b",
                        re.I)
HIGH_PERFORMANCE = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


def human_size(n: float) -> str:
    n = float(n or 0)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("bytes", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def spoken_size(n: float) -> str:
    return human_size(n).replace("GB", "gigabytes").replace("MB", "megabytes").replace("KB", "kilobytes")


@dataclass
class Finding:
    key: str                 # what kind of thing, e.g. "temp", "startup", "unused_app"
    title: str               # one line for the report
    detail: str = ""
    size: int = 0
    fix: str = ""            # what the fix button does; "" = just information
    fix_label: str = ""
    target: str = ""         # a path, a command or an app name the fix works on
    weight: float = 0.0      # how much it matters, for the order
    done: str = ""           # filled in after the fix ran


@dataclass
class ScanState:
    """Shared between the scan (worker thread), the animation and the report (UI thread)."""
    running: bool = False
    phase: int = 0
    path: str = ""
    files: int = 0
    folders: int = 0
    total_bytes: int = 0
    apps: int = 0
    games: int = 0
    startup: int = 0
    started: float = 0.0
    finished: float = 0.0
    findings: list = field(default_factory=list)
    show_report: bool = False
    summary: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def progress(self) -> float:
        return min(1.0, (self.phase + (0.5 if self.running else 1.0)) / len(PHASES))


# ----------------------------------------------------------- the looking ----
def _home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def user_folders(home: Path | None = None) -> list[Path]:
    home = home or _home()
    names = ["Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"]
    out = [home / n for n in names if (home / n).is_dir()]
    for one in home.glob("OneDrive*"):
        if one.is_dir():
            out.append(one)
    return out or [home]


def walk_files(state: ScanState, roots: list[Path], budget: float, now: float | None = None) -> dict:
    """Counts files and folders; keeps the biggest old files and old installers in Downloads."""
    now = now or time.time()
    deadline = time.monotonic() + budget
    big_old: list[tuple[int, str, float]] = []
    installers: list[tuple[int, str, float]] = []
    stack = [str(r) for r in roots]
    seen_dirs = 0
    last_path = 0.0
    while stack and time.monotonic() < deadline:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        seen_dirs += 1
        for e in entries:
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    if e.name.startswith((".", "$")) or e.name in ("node_modules", "AppData"):
                        continue
                    stack.append(e.path)
                    continue
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            state.files += 1
            state.total_bytes += st.st_size
            age = (now - st.st_mtime) / DAY
            if st.st_size >= 500 * 1024 * 1024 and age >= 180:
                big_old.append((st.st_size, e.path, age))
            if "downloads" in d.lower() and e.name.lower().endswith((".exe", ".msi", ".iso", ".zip", ".rar", ".7z")) \
                    and age >= 30:
                installers.append((st.st_size, e.path, age))
        state.folders = seen_dirs
        if time.monotonic() - last_path > 0.05:
            state.path = d
            last_path = time.monotonic()
    big_old.sort(reverse=True)
    installers.sort(reverse=True)
    return {"big_old": big_old[:8], "installers": installers[:20], "complete": not stack}


def folder_size(path: Path, budget: float = 4.0) -> int:
    total = 0
    deadline = time.monotonic() + budget
    stack = [str(path)]
    while stack and time.monotonic() < deadline:
        d = stack.pop()
        try:
            for e in os.scandir(d):
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        total += e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
        except OSError:
            pass
    return total


def _reg_values(root, path: str) -> list[tuple[str, object]]:
    import winreg

    out = []
    try:
        with winreg.OpenKey(root, path) as k:
            i = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                out.append((name, value))
                i += 1
    except OSError:
        pass
    return out


def installed_apps() -> list[dict]:
    """Apps from Windows' own list of installed programs (what Settings > Apps shows)."""
    if not IS_WINDOWS:
        return []
    import winreg

    apps: dict[str, dict] = {}
    spots = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")]
    for root, path in spots:
        try:
            key = winreg.OpenKey(root, path)
        except OSError:
            continue
        with key:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                vals = dict(_reg_values(root, path + "\\" + sub))
                name = str(vals.get("DisplayName") or "").strip()
                if not name or vals.get("SystemComponent") == 1 or vals.get("ParentKeyName"):
                    continue
                if re.search(r"\b(update|hotfix|redistributable|runtime|driver|sdk)\b", name, re.I):
                    continue
                apps[name.lower()] = {
                    "name": name,
                    "size": int(vals.get("EstimatedSize") or 0) * 1024,
                    "location": str(vals.get("InstallLocation") or "").strip().strip('"'),
                    "uninstall": str(vals.get("UninstallString") or "").strip(),
                    "installed": str(vals.get("InstallDate") or ""),
                    "publisher": str(vals.get("Publisher") or ""),
                }
    return sorted(apps.values(), key=lambda a: a["name"].lower())


def find_games(apps: list[dict]) -> list[str]:
    games = {a["name"] for a in apps if GAME_WORDS.search(a["name"]) or GAME_WORDS.search(a.get("publisher", ""))}
    libraries = [Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam" / "steamapps" / "common",
                 Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Epic Games"]
    for lib in libraries:
        try:
            for d in lib.iterdir():
                if d.is_dir() and not d.name.lower().startswith(("steamworks", "launcher", "directx")):
                    games.add(d.name)
        except OSError:
            pass
    return sorted(games)


def startup_apps() -> list[str]:
    """What starts by itself when you sign in to Windows."""
    if not IS_WINDOWS:
        return []
    import winreg

    names = []
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for path in (r"Software\Microsoft\Windows\CurrentVersion\Run",
                     r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"):
            names += [n for n, _ in _reg_values(root, path) if n]
    for folder in (Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup",
                   Path(os.environ.get("ProgramData", "")) / r"Microsoft\Windows\Start Menu\Programs\StartUp"):
        try:
            names += [p.stem for p in folder.iterdir() if p.suffix.lower() in (".lnk", ".exe", ".bat", ".url")]
        except OSError:
            pass
    seen, out = set(), []
    for n in names:
        if n.lower() not in seen and "jarvis" not in n.lower():
            seen.add(n.lower())
            out.append(n)
    return out


def temp_folders() -> list[Path]:
    out = []
    for v in ("TEMP", "TMP"):
        p = os.environ.get(v)
        if p and Path(p).is_dir() and Path(p) not in out:
            out.append(Path(p))
    if IS_WINDOWS:
        win = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Temp"
        if win.is_dir():
            out.append(win)
    return out


def browser_caches() -> list[tuple[str, Path]]:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    out = []
    for name, base in (("Chrome", local / r"Google\Chrome\User Data"), ("Edge", local / r"Microsoft\Edge\User Data"),
                       ("Brave", local / r"BraveSoftware\Brave-Browser\User Data")):
        try:
            for prof in base.iterdir():
                for sub in ("Cache", "Code Cache", "GPUCache"):
                    if (prof / sub).is_dir():
                        out.append((name, prof / sub))
        except OSError:
            pass
    return out


def recycle_bin_size() -> int:
    if not IS_WINDOWS:
        return 0
    import ctypes

    class SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]

    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    try:
        if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            return int(info.i64Size)
    except Exception:
        pass
    return 0


def _rot13(s: str) -> str:
    return s.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
                                     "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm"))


def last_opened() -> dict[str, float]:
    """When you last opened each program, from Windows' own record (UserAssist). Path -> unix time."""
    if not IS_WINDOWS:
        return {}
    import struct
    import winreg

    out: dict[str, float] = {}
    base = r"Software\Microsoft\Windows\CurrentVersion\Explorer\UserAssist"
    try:
        top = winreg.OpenKey(winreg.HKEY_CURRENT_USER, base)
    except OSError:
        return out
    with top:
        i = 0
        while True:
            try:
                guid = winreg.EnumKey(top, i)
            except OSError:
                break
            i += 1
            for name, data in _reg_values(winreg.HKEY_CURRENT_USER, f"{base}\\{guid}\\Count"):
                if not isinstance(data, bytes) or len(data) < 68:
                    continue
                ft = struct.unpack_from("<Q", data, 60)[0]
                if not ft:
                    continue
                when = ft / 10_000_000 - 11644473600
                path = _expand_known_folder(_rot13(name)).lower()
                out[path] = max(out.get(path, 0.0), when)
    return out


_KNOWN = {"{6D809377-6AF0-444B-8957-A3773F02200E}": "ProgramFiles",
          "{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}": "ProgramFiles(x86)",
          "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}": "SystemRoot"}


def _expand_known_folder(path: str) -> str:
    for guid, var in _KNOWN.items():
        if path.upper().startswith(guid):
            base = os.environ.get(var, "")
            if var == "SystemRoot":
                base = os.path.join(base, "System32")
            return base + path[len(guid):]
    return path


def unused_apps(apps: list[dict], opened: dict[str, float], now: float | None = None,
                days: int = 90) -> list[tuple[dict, float | None]]:
    """Apps not opened in `days` days, biggest first. (app, days since last opened, or None if never seen)."""
    now = now or time.time()
    out = []
    for a in apps:
        loc = a.get("location", "").lower().rstrip("\\/")
        if not loc or len(loc) < 6:
            continue
        game = bool(GAME_WORDS.search(a["name"]) or GAME_WORDS.search(a.get("publisher", "")))
        times = [t for p, t in opened.items() if p.startswith(loc)]
        if times:
            age = (now - max(times)) / DAY
            if age >= days:
                out.append((a, age))
        elif not game and a.get("size", 0) >= 200 * 1024 * 1024 and _installed_days(a, now) >= days:
            # (games start from their launcher, so Windows' record often misses them: never guess about a game)
            out.append((a, None))
    out.sort(key=lambda x: -x[0].get("size", 0))
    return out


def _installed_days(app: dict, now: float) -> float:
    d = app.get("installed", "")
    if re.fullmatch(r"\d{8}", d or ""):
        try:
            t = time.mktime(time.strptime(d, "%Y%m%d"))
            return (now - t) / DAY
        except (ValueError, OverflowError):
            pass
    return 9999.0


def _powershell(command: str, timeout: float = 20) -> str:
    if not IS_WINDOWS:
        return ""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                           capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout.strip()
    except Exception:
        return ""


def defender_status() -> dict:
    out = _powershell("Get-MpComputerStatus | Select-Object AntivirusEnabled,RealTimeProtectionEnabled,"
                      "AntivirusSignatureAge,QuickScanAge | ConvertTo-Json -Compress")
    try:
        return json.loads(out) if out else {}
    except ValueError:
        return {}


def power_plan() -> str:
    if not IS_WINDOWS:
        return ""
    try:
        r = subprocess.run(["powercfg", "/getactivescheme"], capture_output=True, text=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        m = re.search(r"\(([^)]+)\)", r.stdout)
        return m.group(1) if m else ""
    except Exception:
        return ""


def game_mode_on() -> bool | None:
    if not IS_WINDOWS:
        return None
    import winreg

    vals = dict(_reg_values(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\GameBar"))
    v = vals.get("AutoGameModeEnabled")
    return None if v is None else bool(v)


def memory_hogs(top: int = 3) -> tuple[float, list[tuple[str, int]]]:
    try:
        import psutil
    except Exception:
        return 0.0, []
    used = psutil.virtual_memory().percent
    per: dict[str, int] = {}
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            name = (p.info["name"] or "").replace(".exe", "")
            per[name] = per.get(name, 0) + p.info["memory_info"].rss
        except Exception:
            pass
    hogs = sorted(per.items(), key=lambda x: -x[1])
    return used, [h for h in hogs if h[0].lower() not in ("system", "memory compression", "")][:top]


# ------------------------------------------------------------ the scan ----
def run_scan(state: ScanState, file_budget: float = 25.0, home: Path | None = None) -> list[Finding]:
    """Looks everywhere, fills `state` as it goes (for the animation) and returns what it found.
    Changes nothing."""
    with state.lock:
        state.running, state.phase, state.findings = True, 0, []
        state.files = state.folders = state.total_bytes = state.apps = state.games = state.startup = 0
        state.started, state.finished, state.show_report = time.monotonic(), 0.0, False
    found: list[Finding] = []
    try:
        # 1. folders and files
        state.phase = 0
        res = walk_files(state, user_folders(home), file_budget)
        for size, path, age in res["big_old"]:
            found.append(Finding("big_old", f"Big file not changed in {int(age)} days: {Path(path).name}",
                                 f"{human_size(size)} in {Path(path).parent}", size, "open_folder", "Show it",
                                 str(Path(path).parent), size / 1e9))
        inst = res["installers"]
        if inst:
            total = sum(s for s, _, _ in inst)
            found.append(Finding("installers", f"{len(inst)} old installers and archives in Downloads",
                                 "Setup files you've already used. You can delete the ones you don't need.",
                                 total, "open_folder", "Open Downloads", str(Path(inst[0][1]).parent),
                                 total / 1e9))
        # 2. apps
        state.phase = 1
        state.path = "Installed programs"
        apps = installed_apps()
        state.apps = len(apps)
        # 3. games
        state.phase = 2
        state.path = "Game libraries"
        games = find_games(apps)
        state.games = len(games)
        # 4. start-up apps
        state.phase = 3
        state.path = "Apps that start with Windows"
        starts = startup_apps()
        state.startup = len(starts)
        if len(starts) >= 6:
            found.append(Finding("startup", f"{len(starts)} apps start by themselves with Windows",
                                 "They slow down start-up and use memory all day: " + ", ".join(starts[:8]),
                                 0, "open_settings", "Choose which start", "ms-settings:startupapps",
                                 2.0 + len(starts) / 5))
        # 5. temporary files and caches
        state.phase = 4
        temp_total = 0
        for t in temp_folders():
            state.path = str(t)
            temp_total += folder_size(t)
        if temp_total >= 300 * 1024 * 1024:
            found.append(Finding("temp", f"{human_size(temp_total)} of temporary files",
                                 "Leftovers apps no longer need. Cleaning them is safe; files still in use are "
                                 "skipped.", temp_total, "clean_temp", "Clean them", "", 1.0 + temp_total / 1e9))
        cache_total = 0
        for _name, path in browser_caches():
            state.path = str(path)
            cache_total += folder_size(path, 2.0)
        if cache_total >= 500 * 1024 * 1024:
            found.append(Finding("browser_cache", f"{human_size(cache_total)} of browser cache",
                                 "Your browser can clear it in its settings (Privacy > Clear browsing data > "
                                 "Cached images and files). Sites will load a little slower the first time.",
                                 cache_total, "", "", "", cache_total / 2e9))
        bin_size = recycle_bin_size()
        if bin_size >= 500 * 1024 * 1024:
            found.append(Finding("recycle_bin", f"{human_size(bin_size)} in the Recycle Bin",
                                 "Emptying it frees the space. What's in it is deleted for good.",
                                 bin_size, "empty_bin", "Empty it", "", bin_size / 1e9))
        # 6. apps you don't use
        state.phase = 5
        state.path = "When each app was last opened"
        for app, age in unused_apps(apps, last_opened())[:8]:
            when = f"not opened in {int(age)} days" if age is not None else "no sign it has been opened"
            found.append(Finding("unused_app", f"{app['name']}: {when}",
                                 f"{human_size(app['size'])}. Its own uninstaller asks you before removing it."
                                 if app.get("size") else "Its own uninstaller asks you before removing it.",
                                 app.get("size", 0), "uninstall" if app.get("uninstall") else "",
                                 "Uninstall", app.get("uninstall", ""), 0.5 + app.get("size", 0) / 2e9))
        # 7. virus protection
        state.phase = 6
        state.path = "Microsoft Defender"
        d = defender_status()
        if d:
            if not d.get("RealTimeProtectionEnabled", True) or not d.get("AntivirusEnabled", True):
                found.append(Finding("defender_off", "Virus protection is switched off",
                                     "Microsoft Defender's real-time protection is off. Turn it back on in "
                                     "Windows Security, unless another antivirus is running.",
                                     0, "open_settings", "Open Windows Security", "windowsdefender:", 9.0))
            age = d.get("QuickScanAge")
            if isinstance(age, int) and age >= 7:
                found.append(Finding("virus_scan", f"No virus scan for {age} days",
                                     "A quick scan with Microsoft Defender takes a few minutes and checks the "
                                     "places viruses usually hide.", 0, "quick_scan", "Run a quick scan", "",
                                     5.0 + min(age, 60) / 20))
        # 8. memory, disk and power
        state.phase = 7
        state.path = "Memory, disk and power settings"
        used, hogs = memory_hogs()
        if used >= 80 and hogs:
            found.append(Finding("memory", f"Memory is {used:.0f}% full",
                                 "Using the most: " + ", ".join(f"{n} ({human_size(b)})" for n, b in hogs)
                                 + ". Closing apps you're not using frees memory and stops lag.",
                                 0, "", "", "", 4.0 + (used - 80) / 5))
        try:
            du = shutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\" if IS_WINDOWS else "/")
            free = du.free / du.total
            if free < 0.15:
                found.append(Finding("disk", f"Only {free * 100:.0f}% of the main drive is free",
                                     f"{human_size(du.free)} left. Windows slows down when the drive is nearly "
                                     "full.", 0, "open_settings", "Open Storage settings",
                                     "ms-settings:storagesense", 6.0 + (0.15 - free) * 40))
        except OSError:
            pass
        plan = power_plan()
        if plan and not re.search(r"high|ultimate|best performance|performance", plan, re.I):
            found.append(Finding("power", f"Power plan is '{plan}'",
                                 "'High performance' gives games and editing more speed. It uses more "
                                 "battery, so it's best when plugged in.", 0, "power_plan",
                                 "Switch to High performance", HIGH_PERFORMANCE, 3.0))
        if game_mode_on() is False:
            found.append(Finding("game_mode", "Game Mode is off",
                                 "Game Mode makes Windows give games priority for smoother FPS.", 0,
                                 "open_settings", "Open Game Mode", "ms-settings:gaming-gamemode", 2.5))
    finally:
        found.sort(key=lambda f: -f.weight)
        with state.lock:
            state.findings = found
            state.phase = len(PHASES) - 1
            state.running = False
            state.finished = time.monotonic()
            state.summary = summary(state, found)
    return found


def summary(state: ScanState, found: list[Finding]) -> str:
    counts = (f"I looked through {state.files:,} files in {state.folders:,} folders, {state.apps} apps"
              f"{f' and {state.games} games' if state.games else ''}.")
    if not found:
        return counts + " Everything looks healthy. Nothing is slowing the laptop down."
    top = "; ".join(f.title for f in found[:3])
    return f"{counts} I found {len(found)} thing{'s' if len(found) != 1 else ''} worth fixing. The biggest: {top}."


# ------------------------------------------------------------ the fixes ----
def apply_fix(f: Finding, opener=None) -> str:
    """Runs one fix, only ever after your yes. Returns a short line saying what happened."""
    opener = opener or _open
    try:
        if f.fix == "clean_temp":
            freed, skipped = clean_temp()
            f.done = f"Cleaned {human_size(freed)}" + (f", {skipped} files in use were left alone" if skipped else "")
        elif f.fix == "empty_bin":
            if IS_WINDOWS:
                import ctypes

                ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x1 | 0x2 | 0x4)
            f.done = "Recycle Bin emptied"
        elif f.fix == "quick_scan":
            threading.Thread(target=_powershell, args=("Start-MpScan -ScanType QuickScan", 3600), daemon=True).start()
            f.done = "Quick virus scan started. Windows Security shows the result"
        elif f.fix == "power_plan":
            if IS_WINDOWS:
                subprocess.run(["powercfg", "/setactive", f.target or HIGH_PERFORMANCE], timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            f.done = "Switched to High performance"
        elif f.fix == "uninstall":
            if IS_WINDOWS and f.target:
                subprocess.Popen(f.target)
            f.done = "The app's own uninstaller is open: it asks you before removing anything"
        elif f.fix in ("open_folder", "open_settings"):
            opener(f.target)
            f.done = "Opened"
        else:
            f.done = "Nothing to do"
    except Exception as exc:
        log.exception("fix failed")
        f.done = f"That didn't work: {exc}"
    return f.done


def _open(target: str) -> None:
    if IS_WINDOWS:
        os.startfile(target)  # noqa: S606 (opens a folder or a Settings page)
    else:
        log.info("would open %s", target)


def clean_temp(folders: list[Path] | None = None, older_than: float = DAY, now: float | None = None) -> tuple[int, int]:
    """Deletes temporary files older than a day. Files in use are skipped. (bytes freed, files skipped)"""
    now = now or time.time()
    freed = skipped = 0
    for base in folders if folders is not None else temp_folders():
        for root, dirs, files in os.walk(base, topdown=False):
            for name in files:
                p = os.path.join(root, name)
                try:
                    st = os.stat(p)
                    if now - st.st_mtime < older_than:
                        continue
                    os.remove(p)
                    freed += st.st_size
                except OSError:
                    skipped += 1
            for name in dirs:
                try:
                    os.rmdir(os.path.join(root, name))       # only removes folders that are now empty
                except OSError:
                    pass
    return freed, skipped


# --------------------------------------------------------- the pictures ----
def make_windows(state: ScanState):
    """The scanning animation and the report window. Built only when Qt is running."""
    from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QRadialGradient
    from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget)

    class ScanWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                                | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.rnd = random.Random()
            self.big = QFont("Segoe UI", 26, QFont.Weight.Light)
            self.mid = QFont("Consolas", 12)
            self.small = QFont("Consolas", 10)
            self.trail: list[tuple[str, float]] = []
            self.blips: list[list[float]] = []
            self.clock = 0.0
            self.alpha = 0.0
            self._last = time.monotonic()
            self.timer = QTimer(self)
            self.timer.timeout.connect(self._tick)
            self.timer.start(16)

        def _tick(self) -> None:
            now = time.monotonic()
            dt = min(0.1, now - self._last)
            self._last = now
            showing = state.running or (state.finished and now - state.finished < 2.5)
            self.alpha += ((1.0 if showing else 0.0) - self.alpha) * min(1.0, dt * 4)
            if self.alpha < 0.01 and not showing:
                if self.isVisible():
                    self.hide()
                return
            if not self.isVisible():
                screen = QGuiApplication.primaryScreen()
                if screen is not None:
                    self.setGeometry(screen.geometry())
                self.trail, self.blips = [], []
                self.show()
            self.advance(dt)
            self.update()

        def advance(self, dt: float) -> None:
            self.clock += dt
            p = state.path
            if p and (not self.trail or self.trail[-1][0] != p):
                self.trail.append((p, self.clock))
                self.trail = self.trail[-9:]
                if state.running:
                    self.blips.append([self.rnd.uniform(0, 2 * math.pi), self.rnd.uniform(0.2, 0.95), 1.0])
            for b in self.blips:
                b[2] -= dt * 0.7
            self.blips = [b for b in self.blips if b[2] > 0][-40:]

        def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
            q = QPainter(self)
            self.draw(q, self.width(), self.height())
            q.end()

        def draw(self, q, w: int, h: int) -> None:
            a = self.alpha
            q.setRenderHint(QPainter.RenderHint.Antialiasing)
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            q.fillRect(QRectF(0, 0, w, h), QColor(2, 8, 18, int(200 * a)))
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            k = max(0.6, min(1.3, min(w, h) / 1080))
            cx, cy, R = w * 0.30, h * 0.50, 260 * k
            blue = lambda al: QColor(90, 210, 255, max(0, min(255, int(al * a))))  # noqa: E731
            # radar
            q.setPen(Qt.PenStyle.NoPen)
            g = QRadialGradient(QPointF(cx, cy), R)
            g.setColorAt(0.0, QColor(10, 40, 70, int(200 * a)))
            g.setColorAt(1.0, QColor(4, 14, 30, int(230 * a)))
            q.setBrush(g)
            q.drawEllipse(QPointF(cx, cy), R, R)
            for i in range(1, 5):
                q.setPen(QPen(blue(70), 1))
                q.setBrush(Qt.BrushStyle.NoBrush)
                q.drawEllipse(QPointF(cx, cy), R * i / 4, R * i / 4)
            q.drawLine(QPointF(cx - R, cy), QPointF(cx + R, cy))
            q.drawLine(QPointF(cx, cy - R), QPointF(cx, cy + R))
            sweep = (self.clock * 2.2) % (2 * math.pi)
            for j in range(26):                                   # the fading sweep
                ang = sweep - j * 0.03
                q.setPen(QPen(blue(180 * (1 - j / 26)), 3 if j == 0 else 2))
                q.drawLine(QPointF(cx, cy), QPointF(cx + R * math.cos(ang), cy + R * math.sin(ang)))
            for ang, dist, life in self.blips:
                x, y = cx + R * dist * math.cos(ang), cy + R * dist * math.sin(ang)
                q.setPen(Qt.PenStyle.NoPen)
                q.setBrush(QColor(140, 240, 255, int(255 * life * a)))
                q.drawEllipse(QPointF(x, y), 4 + 4 * life, 4 + 4 * life)
            q.setPen(QPen(blue(220), 2))
            q.setBrush(Qt.BrushStyle.NoBrush)
            q.drawArc(QRectF(cx - R - 14, cy - R - 14, 2 * R + 28, 2 * R + 28), int(-self.clock * 90 * 16) % 5760,
                      int(state.progress() * 360 * 16))
            # the words
            x0 = w * 0.55
            q.setFont(self.big)
            q.setPen(QColor(210, 240, 255, int(255 * a)))
            title = "SYSTEM SCAN" if state.running else "SCAN COMPLETE"
            q.drawText(QPointF(x0, h * 0.22), title)
            q.setFont(self.mid)
            stats = [("FILES", f"{state.files:,}"), ("FOLDERS", f"{state.folders:,}"), ("APPS", str(state.apps)),
                     ("GAMES", str(state.games)), ("START-UP", str(state.startup)),
                     ("SIZE", human_size(state.total_bytes))]
            for i, (label, val) in enumerate(stats):
                xx, yy = x0 + (i % 3) * 190 * k, h * 0.29 + (i // 3) * 46
                q.setPen(blue(150))
                q.drawText(QPointF(xx, yy), label)
                q.setPen(QColor(255, 255, 255, int(240 * a)))
                q.drawText(QPointF(xx, yy + 20), val)
            yy = h * 0.43
            for i, name in enumerate(PHASES):
                done = i < state.phase or not state.running
                now_ = i == state.phase and state.running
                q.setPen(QColor(150, 255, 190, int(230 * a)) if done else
                         (QColor(255, 255, 255, int(255 * a)) if now_ else blue(110)))
                mark = "[ OK ]" if done else ("[ >> ]" if now_ else "[    ]")
                q.drawText(QPointF(x0, yy + i * 24), f"{mark}  {name}")
            q.setFont(self.small)
            base = h * 0.43 + len(PHASES) * 24 + 26
            for i, (path, _t) in enumerate(reversed(self.trail)):
                q.setPen(blue(220 * (1 - i / 10)))
                text = path if len(path) < 90 else "..." + path[-87:]
                q.drawText(QPointF(x0, base + i * 17), ("scanning  " if i == 0 and state.running else "          ")
                           + text)
            bw = min(560 * k, w * 0.4)
            by = base + 9 * 17 + 10
            q.setPen(QPen(blue(200), 1))
            q.drawRect(QRectF(x0, by, bw, 8))
            q.fillRect(QRectF(x0 + 2, by + 2, (bw - 4) * state.progress(), 4), blue(230))
            q.setPen(QColor(255, 255, 255, int(230 * a)))
            q.drawText(QPointF(x0 + bw + 12, by + 9), f"{int(state.progress() * 100)}%")

    class ReportWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("Jarvis - Laptop health")
            self.setMinimumSize(720, 520)
            self.setStyleSheet("QWidget { background: #0b1220; color: #dbeafe; font-size: 14px; }"
                               "QPushButton { background: #2563eb; color: white; border: none; border-radius: 6px;"
                               " padding: 7px 14px; } QPushButton:disabled { background: #334155; color: #94a3b8; }"
                               "QLabel#t { font-size: 18px; color: #7dd3fc; } QLabel#d { color: #94a3b8; }")
            self.lay = QVBoxLayout(self)
            self.shown_for = 0.0
            self.timer = QTimer(self)
            self.timer.timeout.connect(self._tick)
            self.timer.start(300)

        def _tick(self) -> None:
            if state.show_report and state.finished and not state.running:
                state.show_report = False
                if self.shown_for != state.finished:
                    self.shown_for = state.finished
                    self.fill()
                self.show()
                self.raise_()
                self.activateWindow()

        def fill(self) -> None:
            while self.lay.count():
                item = self.lay.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            t = QLabel("Laptop health")
            t.setObjectName("t")
            self.lay.addWidget(t)
            s = QLabel(state.summary + "\nNothing changes until you press a button.")
            s.setWordWrap(True)
            self.lay.addWidget(s)
            box = QWidget()
            col = QVBoxLayout(box)
            for f in list(state.findings):
                row = QHBoxLayout()
                text = QLabel(f"<b>{_esc(f.title)}</b><br><span style='color:#94a3b8'>{_esc(f.detail)}</span>")
                text.setWordWrap(True)
                row.addWidget(text, 1)
                if f.fix:
                    b = QPushButton(f.done or f.fix_label)
                    b.setEnabled(not f.done)
                    b.clicked.connect(lambda _=False, f=f, b=b: self.run_fix(f, b))
                    row.addWidget(b)
                col.addLayout(row)
            col.addStretch(1)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setWidget(box)
            self.lay.addWidget(area, 1)
            close = QPushButton("Close")
            close.clicked.connect(self.hide)
            self.lay.addWidget(close)

        def run_fix(self, f, button) -> None:
            button.setEnabled(False)
            button.setText("Working...")

            def work():
                apply_fix(f)
            th = threading.Thread(target=work, daemon=True)
            th.start()
            QTimer.singleShot(300, lambda: self._wait(th, f, button))

        def _wait(self, th, f, button) -> None:
            if th.is_alive():
                QTimer.singleShot(300, lambda: self._wait(th, f, button))
                return
            button.setText(f.done[:40] or "Done")

    return ScanWindow(), ReportWindow()


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
