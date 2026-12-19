"""Install helper for Jarvis: downloads the offline speech model and makes shortcuts.
Run by 'Install Jarvis.bat'; not meant to be run by hand."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
ROOT = CODE_DIR.parent
MODELS_DIR = ROOT / "models"
VENV_PYW = ROOT / "venv" / "Scripts" / "pythonw.exe"
MODEL_URL = "https://alphacephei.com/vosk/models/{name}.zip"
SPEAKER_MODEL = "vosk-model-spk-0.4"


def say(msg: str) -> None:
    print(msg, flush=True)


def ensure_settings() -> dict:
    settings = ROOT / "settings.json"
    if not settings.exists():
        shutil.copyfile(CODE_DIR / "default_settings.json", settings)
        say("  Created your settings file.")
    else:
        add_new_settings(settings)
    try:
        return json.loads(settings.read_text(encoding="utf-8-sig"))
    except Exception:
        return json.loads((CODE_DIR / "default_settings.json").read_text(encoding="utf-8"))


def add_new_settings(settings: Path) -> None:
    """Keep the user's values, and add any settings that are new in this version."""
    defaults = json.loads((CODE_DIR / "default_settings.json").read_text(encoding="utf-8"))
    sys.path.insert(0, str(CODE_DIR))
    from jarvis import SettingsMistake, find_keys_in_text, parse_settings_text

    text = settings.read_text(encoding="utf-8-sig", errors="replace")
    try:
        user, _ = parse_settings_text(text)
    except SettingsMistake as exc:
        shutil.copyfile(settings, settings.with_name("settings (broken copy).json"))
        user = find_keys_in_text(text)
        say(f"  Your settings file had a typing mistake ({exc.plain}).")
        say("  Made a fresh one" + (" and kept your AI key" if user else "") +
            ". The old file is saved as 'settings (broken copy).json'.")
        user["_fresh"] = True
    fresh = user.pop("_fresh", False)
    if fresh and not user.get("anthropic_api_key"):
        if user.get("openai_api_key"):
            user["ai_provider"] = "chatgpt"
        elif user.get("gemini_api_key"):
            user["ai_provider"] = "gemini"
    missing = [k for k in defaults if k not in user]
    old_wake = " ".join(str(user.get("wake_phrase", "")).lower().replace("!", " ").replace(",", " ").split())
    if old_wake in ("wake up daddy is home", "wake up daddy's home", "hey jarvis wake up"):
        user["wake_phrase"] = defaults["wake_phrase"]        # the new phrase: "Hey Jarvis"
        missing = missing or ["wake_phrase"]
    if user.get("end_of_speech_pause") in (0.6, 0.8):     # old defaults: V17 waits a little longer
        user["end_of_speech_pause"] = defaults["end_of_speech_pause"]
    if user.get("boot_seconds") == 5:
        user["boot_seconds"] = defaults["boot_seconds"]
    if not missing and "home_routine_opens" not in user:
        say("  Kept your existing settings.")
        return
    merged = {}
    for k, v in defaults.items():          # new layout, the user's own values
        merged[k] = user.get(k, v)
    for k, v in user.items():
        if k not in merged and k not in ("hotword", "hotword_sound_alikes", "stay_awake_seconds"):
            merged[k] = v
    if user.get("hotword_sound_alikes") and "name_sound_alikes" not in user:
        merged["name_sound_alikes"] = user["hotword_sound_alikes"]
    if user.get("ai_model") and "claude_model" not in user:
        merged["claude_model"] = user["ai_model"]
        merged.pop("ai_model", None)
    for k in ("_help", "_ai_help", "_voice_help"):
        if k in defaults:
            merged[k] = defaults[k]
    # Jarvis no longer opens anything by itself, and finds installed apps by name
    merged.pop("home_routine_opens", None)
    if "Opening your things now" in str(merged.get("home_routine_greeting", "")):
        merged["home_routine_greeting"] = defaults["home_routine_greeting"]
    old_targets = {"chrome": "chrome.exe", "edge": "msedge.exe", "spotify": "spotify:", "whatsapp": "whatsapp:",
                   "capcut": "%LOCALAPPDATA%\\CapCut\\Apps\\CapCut.exe", "camera": "microsoft.windows.camera:"}
    apps = dict(merged.get("apps") or {})
    for name, old in old_targets.items():
        if apps.get(name) == old and name in defaults["apps"]:
            apps[name] = defaults["apps"][name]
    merged["apps"] = apps
    backup = settings.with_name("settings (before update).json")
    shutil.copyfile(settings, backup)
    settings.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    say("  Kept your settings and added the new options.")


def download_model(name: str) -> None:
    target = MODELS_DIR / name
    if (target / "am").exists() or (target / "conf").exists():
        say("  Speech model already downloaded.")
        return
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    url = MODEL_URL.format(name=name)
    say("  Downloading the offline speech model (about 40 MB)...")
    tmp = Path(tempfile.gettempdir()) / f"{name}.zip"

    def progress(blocks, block_size, total):
        if total > 0:
            pct = min(100, blocks * block_size * 100 // total)
            print(f"\r  {pct:3d}% ", end="", flush=True)

    urllib.request.urlretrieve(url, tmp, progress)
    print()
    with zipfile.ZipFile(tmp) as zf:
        zf.extractall(MODELS_DIR)
    tmp.unlink(missing_ok=True)
    if not target.exists():
        raise RuntimeError(f"The speech model did not unpack to {target}")
    say("  Speech model ready.")


WHISPER_STATUS = ROOT / "whisper_status.json"
WHISPER_LOG = ROOT / "whisper-install.log"
WHISPER_FILES = ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt", "preprocessor_config.json"]
WHISPER_REPOS = {"tiny": "Systran/faster-whisper-tiny", "base": "Systran/faster-whisper-base",
                 "small": "Systran/faster-whisper-small", "medium": "Systran/faster-whisper-medium"}
WHISPER_MB = {"tiny": 75, "base": 145, "small": 480, "medium": 1500}


def _wlog(msg: str) -> None:
    """A plain record of the Whisper install, so a failure can be read afterwards."""
    try:
        import datetime
        with open(WHISPER_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except OSError:
        pass


def _whisper_program_ok() -> bool:
    """Is faster-whisper installed in Jarvis's Python? Checked in a fresh process."""
    try:
        r = subprocess.run([sys.executable, "-c", "import faster_whisper"], capture_output=True, text=True,
                           timeout=180, **_no_window())
    except Exception as exc:
        _wlog(f"import check failed to run: {exc}")
        return False
    if r.returncode != 0:
        _wlog("import faster_whisper failed:\n" + (r.stderr or "")[-3000:])
    return r.returncode == 0


def _no_window() -> dict:
    if sys.platform.startswith("win"):
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _install_whisper_program(tries: int = 3) -> str:
    """pip install faster-whisper, with retries for a slow connection. '' if fine, else the reason."""
    if _whisper_program_ok():
        return ""
    req = CODE_DIR / "requirements-whisper.txt"
    reason = "the faster-whisper program would not install"
    for attempt in range(1, tries + 1):
        say(f"  Installing the sharper hearing program (try {attempt} of {tries})...")
        cmd = [sys.executable, "-m", "pip", "install", "-r", str(req), "--disable-pip-version-check",
               "--timeout", "60", "--retries", "5", "--prefer-binary"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, **_no_window())
            _wlog(f"pip try {attempt}: exit {r.returncode}\n{(r.stdout or '')[-2000:]}\n{(r.stderr or '')[-4000:]}")
            if r.returncode == 0 and _whisper_program_ok():
                return ""
            last = [ln for ln in (r.stderr or "").splitlines() if ln.strip()]
            if last:
                reason = last[-1].strip()[:200]
        except Exception as exc:
            reason = f"pip could not run ({exc})"
            _wlog(reason)
    return reason


def _download(url: str, dest: Path, tries: int = 4) -> None:
    """Download one file, picking up where a broken download stopped."""
    import time
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, tries + 1):
        have = part.stat().st_size if part.exists() else 0
        req = urllib.request.Request(url, headers={"User-Agent": "jarvis-setup"})
        if have:
            req.add_header("Range", f"bytes={have}-")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                if have and resp.status != 206:
                    have = 0                                  # the server started again from the top
                with open(part, "ab" if have else "wb") as f:
                    shutil.copyfileobj(resp, f, 1024 * 1024)
            part.replace(dest)
            return
        except Exception as exc:
            _wlog(f"download {url} try {attempt}: {exc}")
            if attempt == tries:
                raise
            time.sleep(3 * attempt)


def _download_whisper_model(size: str, target: Path) -> str:
    """'' if the model is on the laptop, else the reason it isn't."""
    if (target / "model.bin").exists() and (target / "config.json").exists():
        return ""
    target.mkdir(parents=True, exist_ok=True)
    reasons = []
    # 1) the normal way, through faster-whisper
    for env in ({}, {"HF_HUB_DISABLE_XET": "1", "HF_HUB_ENABLE_HF_TRANSFER": "0"}):
        code = ("import sys; from faster_whisper import download_model; "
                "download_model(sys.argv[1], output_dir=sys.argv[2])")
        try:
            r = subprocess.run([sys.executable, "-c", code, size, str(target)], capture_output=True, text=True,
                               timeout=3600, env={**os.environ, "HF_HUB_DOWNLOAD_TIMEOUT": "60", **env},
                               **_no_window())
            _wlog(f"download_model({size}) {env or ''}: exit {r.returncode}\n{(r.stderr or '')[-3000:]}")
            if (target / "model.bin").exists():
                return ""
            tail = [ln for ln in (r.stderr or "").splitlines() if ln.strip()]
            reasons.append(tail[-1][:200] if tail else f"exit {r.returncode}")
        except Exception as exc:
            reasons.append(str(exc)[:200])
            _wlog(f"download_model({size}) failed to run: {exc}")
    # 2) plain downloads of each file, which survive a flaky connection
    repo = WHISPER_REPOS.get(size)
    if repo:
        try:
            for name in WHISPER_FILES:
                url = f"https://huggingface.co/{repo}/resolve/main/{name}"
                try:
                    _download(url, target / name)
                except Exception:
                    if name in ("preprocessor_config.json",):    # not in every model
                        continue
                    raise
            if (target / "model.bin").exists():
                return ""
        except Exception as exc:
            reasons.append(str(exc)[:200])
    return "; ".join(reasons) or "the download did not finish"


def _whisper_runs(target: Path) -> str:
    """Load the model and hear one second of silence, in a separate process, so a laptop whose
    processor can't run it never takes Jarvis down. '' if it works."""
    code = ("import sys, numpy as np\n"
            "from faster_whisper import WhisperModel\n"
            "m = WhisperModel(sys.argv[1], device='cpu', compute_type='int8')\n"
            "segs, _ = m.transcribe(np.zeros(16000, dtype=np.float32), language='en')\n"
            "list(segs)\nprint('ok')\n")
    try:
        r = subprocess.run([sys.executable, "-c", code, str(target)], capture_output=True, text=True,
                           timeout=600, **_no_window())
    except Exception as exc:
        return f"the test run failed ({exc})"
    _wlog(f"test run: exit {r.returncode}\n{(r.stdout or '')[-500:]}\n{(r.stderr or '')[-3000:]}")
    if r.returncode == 0 and "ok" in (r.stdout or ""):
        return ""
    tail = [ln for ln in (r.stderr or "").splitlines() if ln.strip()]
    return (tail[-1][:200] if tail else f"it stopped with code {r.returncode}")


def _write_status(ok: bool, size: str, reason: str) -> None:
    import time
    try:
        WHISPER_STATUS.write_text(json.dumps({"ok": ok, "model": size, "reason": reason,
                                              "checked": time.time()}, indent=1), encoding="utf-8")
    except OSError:
        pass


def install_whisper(cfg: dict) -> bool:
    """V17: the sharper hearing. Installs the program, downloads the model (falling back to the
    smaller 'base' model if 'small' won't come down), and checks it really runs on this laptop.
    Never stops the rest of the install; always ends with one clear line."""
    engine = str(cfg.get("speech_engine") or "whisper").strip().lower()
    if engine == "vosk":
        say("  Sharper hearing (Whisper) is turned off in the settings; skipping it.")
        return False
    size = str(cfg.get("whisper_model") or "small").strip() or "small"
    _wlog(f"--- install start (model {size}, python {sys.version.split()[0]})")
    reason = _install_whisper_program()
    used = size
    if not reason:
        sizes = [size] + (["base"] if size not in ("base", "tiny") else [])
        for each in sizes:
            target = MODELS_DIR / f"whisper-{each}"
            say(f"  Getting the sharper hearing model '{each}' (about {WHISPER_MB.get(each, 480)} MB)...")
            reason = _download_whisper_model(each, target)
            if not reason:
                say("  Checking it runs on this laptop...")
                reason = _whisper_runs(target)
            if not reason:
                used = each
                break
            say(f"  That didn't work: {reason}")
    ok = not reason
    _write_status(ok, used, reason)
    _wlog(f"--- result: {'OK' if ok else 'FAILED: ' + reason}")
    say("")
    if ok:
        say(f"  SHARPER HEARING: ON (Whisper '{used}').")
        if used != size:
            say(f"  (The '{size}' model wouldn't download, so the smaller '{used}' one is used.)")
    else:
        say("  SHARPER HEARING: NOT WORKING.")
        say(f"  Reason: {reason}")
        say("  Jarvis still works with his basic hearing, and he will try again by himself.")
        say(f"  The details are in {WHISPER_LOG}")
    say("")
    return ok


def download_whisper_model(cfg: dict) -> None:
    """Kept for older callers: now does the whole sharper-hearing install."""
    install_whisper(cfg)


def make_key_file() -> None:
    key_file = ROOT / "Paste your key here.txt"
    if not key_file.exists():
        key_file.write_text(
            "Paste your ChatGPT, Claude or Google AI Studio (Gemini) key on the empty line below.\n"
            "Then press Ctrl+S to save, and close this file.\n"
            "Jarvis picks it up within a few seconds, keeps it in its settings, and empties this file again.\n"
            "\n\n", encoding="utf-8")


def download_voice_id_model() -> None:
    """Small extra model that tells voices apart, for "only my voice". Optional."""
    target = MODELS_DIR / SPEAKER_MODEL
    if (target / "final.ext.raw").exists():
        say("  Voice recognition model already downloaded.")
        return
    try:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        say("  Downloading the voice recognition model (about 13 MB)...")
        tmp = Path(tempfile.gettempdir()) / f"{SPEAKER_MODEL}.zip"
        urllib.request.urlretrieve(MODEL_URL.format(name=SPEAKER_MODEL), tmp)
        with zipfile.ZipFile(tmp) as zf:
            zf.extractall(MODELS_DIR)
        tmp.unlink(missing_ok=True)
        say("  Voice recognition model ready.")
    except Exception as exc:
        say(f"  Couldn't download the voice recognition model ({exc}).")
        say("  Jarvis still works, but will answer any voice. Run the installer again later to retry.")


def make_shortcut(link: Path, target: Path, args: str = "", workdir: Path | None = None,
                  description: str = "") -> None:
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:J_LINK);"
        "$s.TargetPath=$env:J_TARGET;$s.Arguments=$env:J_ARGS;"
        "$s.WorkingDirectory=$env:J_WD;$s.Description=$env:J_DESC;$s.Save()"
    )
    env = dict(os.environ, J_LINK=str(link), J_TARGET=str(target), J_ARGS=args,
               J_WD=str(workdir or target.parent), J_DESC=description)
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                   check=True, env=env, capture_output=True)


def special_folder(name: str) -> Path:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"[Environment]::GetFolderPath('{name}')"],
        capture_output=True, text=True, check=True,
    )
    return Path(out.stdout.strip())


def make_shortcuts() -> None:
    jarvis_py = CODE_DIR / "jarvis.py"
    startup = special_folder("Startup")
    desktop = special_folder("Desktop")
    programs = special_folder("Programs")
    run_args = f'"{jarvis_py}"'

    make_shortcut(startup / "Jarvis.lnk", VENV_PYW, run_args, ROOT, "Starts Jarvis when you sign in")
    say("  Jarvis will start by itself every time you sign in to Windows.")
    for folder in (desktop, programs):
        try:
            make_shortcut(folder / "Jarvis.lnk", VENV_PYW, run_args, ROOT, "Start Jarvis")
            make_shortcut(folder / "Jarvis Settings.lnk", Path(os.environ.get("WINDIR", r"C:\Windows")) /
                          "notepad.exe", f'"{ROOT / "settings.json"}"', ROOT, "Change Jarvis settings")
            make_shortcut(folder / "Jarvis AI key.lnk", VENV_PYW, f'"{CODE_DIR / "set_key.py"}"', ROOT,
                          "Paste your ChatGPT, Claude or Gemini key for Jarvis")
        except Exception as exc:
            say(f"  (Could not add shortcuts to {folder}: {exc})")
    say("  Added 'Jarvis', 'Jarvis AI key' and 'Jarvis Settings' to your desktop and Start menu.")


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "whisper":
        # Jarvis runs this himself to (re)install his sharper hearing
        return 0 if install_whisper(ensure_settings()) else 3
    if len(sys.argv) < 2 or sys.argv[1] != "install":
        say("Usage: setup_helper.py install")
        return 2
    cfg = ensure_settings()
    download_model(cfg.get("speech_model") or "vosk-model-small-en-in-0.4")
    download_voice_id_model()
    install_whisper(cfg)
    make_key_file()
    if sys.platform.startswith("win"):
        make_shortcuts()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        say(f"\n  Something went wrong: {exc}")
        sys.exit(1)
