"""Every app on the laptop, in Jarvis's settings.

Each time Jarvis starts it lists what's installed, all on the laptop with no internet:
- the Start menu (normal programs, shortcuts and Microsoft Store apps),
- Windows' list of installed programs (for programs with no Start menu shortcut),
- Steam games.
New ones are added to "apps" in settings.json, so "open <app name>" finds them. Your own entries are
never changed or removed. Apps that Jarvis added and that are no longer installed are taken out again.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

log = logging.getLogger("jarvis")
IS_WINDOWS = sys.platform == "win32"

JUNK = re.compile(r"\b(uninstall\w*|uninst|readme|read me|help|documentation|manual|release notes|license|"
                  r"licence|website|web site|safe mode|repair|changelog|what's new|eula|setup|"
                  r"installer|updater|update|crash ?reporter|debug|diagnostic\w*)\b", re.I)
_VERSION = re.compile(r"\s*(?:\((?:x64|x86|64[- ]bit|32[- ]bit|[^)]*version[^)]*)\)|\b(?:x64|x86|64[- ]bit|32[- ]bit)\b|"
                      r"\bv?\d+(?:\.\d+)+\b|\b(?:19|20)\d\d\b)\s*", re.I)


def spoken_key(name: str) -> str:
    """'Adobe Premiere Pro 2025 (x64)' -> 'adobe premiere pro': the way you'd say it."""
    n = _VERSION.sub(" ", name)
    n = n.replace("&", " and ").replace("+", " plus ")
    n = re.sub(r"[^a-z0-9' ]+", " ", n.lower())
    n = re.sub(r"\s+", " ", n).strip()
    return n or re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", name.lower())).strip()


def start_menu_apps() -> list[tuple[str, str]]:
    """(name, 'app:Name') for everything in the Start menu, Store apps included."""
    if not IS_WINDOWS:
        return []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress"],
            capture_output=True, timeout=30, creationflags=0x08000000)
        data = json.loads(out.stdout.decode("utf-8", "replace") or "[]")
    except Exception as exc:
        log.warning("Couldn't read the Start menu: %s", exc)
        return []
    if isinstance(data, dict):
        data = [data]
    return [(str(a["Name"]), "app:" + str(a["Name"])) for a in data if a.get("Name") and a.get("AppID")]


def _exe_from_icon(icon: str) -> str | None:
    p = icon.split(",")[0].strip().strip('"')
    p = os.path.expandvars(p)
    if p.lower().endswith(".exe") and not JUNK.search(Path(p).stem) and Path(p).exists():
        return p
    return None


def registry_apps() -> list[tuple[str, str]]:
    """(name, path to its .exe) for installed programs, and Steam games as steam://rungameid/N."""
    if not IS_WINDOWS:
        return []
    import winreg

    out: list[tuple[str, str]] = []
    spots = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")]
    for root, path in spots:
        try:
            top = winreg.OpenKey(root, path)
        except OSError:
            continue
        with top:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(top, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(top, sub) as k:
                        def val(name):
                            try:
                                return winreg.QueryValueEx(k, name)[0]
                            except OSError:
                                return None
                        name = str(val("DisplayName") or "").strip()
                        if not name or val("SystemComponent") == 1 or val("ParentKeyName"):
                            continue
                        if re.search(r"\b(update|hotfix|redistributable|runtime|driver|sdk|"
                                     r"framework|library|plugin|plug-in|codec)\b", name, re.I):
                            continue
                        steam = re.fullmatch(r"Steam App (\d+)", sub)
                        if steam:
                            out.append((name, f"steam://rungameid/{steam.group(1)}"))
                            continue
                        exe = _exe_from_icon(str(val("DisplayIcon") or ""))
                        if exe:
                            out.append((name, exe))
                except OSError:
                    continue
    return out


def collect() -> list[tuple[str, str]]:
    """Every app found on this laptop: (name as Windows shows it, how to open it)."""
    found = start_menu_apps() + registry_apps()
    return [(n, t) for n, t in found if not JUNK.search(n)]


def merge(apps: dict, found: list[tuple[str, str]], added_before: list[str]) -> tuple[dict, list[str], int]:
    """New apps go into the list; your own entries stay exactly as they are. Apps that Jarvis added
    earlier and that are gone now are taken out. Returns (apps, the names Jarvis added, how many are new)."""
    out = dict(apps)
    added_before = [a for a in added_before if isinstance(a, str)]
    yours = {k for k in out if k not in added_before}
    known_targets = {str(v).lower() for k, v in out.items() if k in yours}
    for k, v in out.items():
        if k in yours:
            for part in str(v).split("|"):
                known_targets.add(part.strip().lower())
    now: dict[str, str] = {}
    for name, target in found:
        k = spoken_key(name)
        if not k or k in yours or target.lower() in known_targets:
            continue
        if k in now and now[k].startswith("app:"):         # the Start menu way is the better one
            continue
        now[k] = target
    for k in added_before:                                  # gone from the laptop: take it out
        if k not in now:
            out.pop(k, None)
    new = 0
    for k, target in sorted(now.items()):
        if k not in out:
            new += 1
        out[k] = target
    return out, sorted(now), new
