"""
Jarvis - a British butler-style voice assistant for Windows.

Runs quietly in the background (tray icon near the clock).
  * Say "Hey Jarvis!"  -> start-up show + greeting.
  * Say "Wake up, daddy is home, Jarvis"  -> the same, and he sings "All hail to King Kabir, sir!"
  * Say "Jarvis" (then a command)   -> it answers.
Settings live in settings.json next to this folder.
"""

from __future__ import annotations

import collections
import datetime as _dt
import difflib
import json
import logging
import math
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote_plus

import answers
import apps_list
import claude_watch
import control
import hearing
import phone
import request_ids
import scan
import spotify
import watch

IS_WINDOWS = sys.platform.startswith("win")

# ---------------------------------------------------------------- paths ----
CODE_DIR = Path(__file__).resolve().parent
ROOT = CODE_DIR.parent                      # %LOCALAPPDATA%\Jarvis when installed
SETTINGS_FILE = ROOT / "settings.json"
DEFAULT_SETTINGS_FILE = CODE_DIR / "default_settings.json"
MODELS_DIR = ROOT / "models"
LOG_FILE = ROOT / "jarvis.log"
WHISPER_STATUS_FILE = ROOT / "whisper_status.json"      # written by setup_helper after each Whisper install
PID_FILE = ROOT / "jarvis.pid"
LAST_SCAN_FILE = ROOT / "last_scan.txt"
VOICEPRINT_FILE = ROOT / "voiceprint.json"
SESSION_FILE = ROOT / "last_session.json"
PREVIOUS_SESSION_FILE = ROOT / "previous_session.json"
SPEAKER_MODEL = "vosk-model-spk-0.4"
VOICE_CACHE_DIR = ROOT / "voice_cache"
SONGS_FILE = ROOT / "songs.json"

log = logging.getLogger("jarvis")


def setup_logging() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
    if sys.stdout is not None and sys.stdout.isatty():
        handlers.append(logging.StreamHandler(sys.stdout))
    class NoKeys(logging.Formatter):          # never write an AI key into the log
        def format(self, record):
            return hide_keys(super().format(record))

    for h in handlers:
        h.setFormatter(NoKeys("%(asctime)s  %(levelname)s  %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    for noisy in ("google_genai", "httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # keep the log small
    try:
        if LOG_FILE.stat().st_size > 2_000_000:
            LOG_FILE.write_text("", encoding="utf-8")
    except OSError:
        pass


# ------------------------------------------------- forgiving settings ----
KEY_FIELDS = ("anthropic_api_key", "openai_api_key", "gemini_api_key")
# Google AI Studio keys: older ones start with AIza, newer "auth keys" start with AQ. (with dots inside)
KEY_PATTERN = r"(?:sk-[A-Za-z0-9_\-]+|AIza[A-Za-z0-9_\-]+|(?<![A-Za-z0-9])AQ\.[A-Za-z0-9_\-.]+)"
PROVIDER_FIELD = {"claude": "anthropic_api_key", "openai": "openai_api_key", "gemini": "gemini_api_key"}
BRAND = {"claude": "Claude", "openai": "ChatGPT", "gemini": "Gemini"}


class SettingsMistake(ValueError):
    def __init__(self, line: int, plain: str) -> None:
        super().__init__(plain)
        self.line = line
        self.plain = plain


def clean_key(value) -> str:
    """A pasted key, tidied: no spaces, line breaks, quotes, 'Bearer' or invisible characters."""
    k = str(value or "")
    k = re.sub(r"[\s​‌‍﻿ ]+", "", k)
    k = k.strip("\"'“”‘’`,;.")             # quotes, or a full stop typed after the key
    if k.lower().startswith("bearer"):
        k = k[6:]
    return k.rstrip(".")


def key_provider(key: str) -> str | None:
    if key.startswith("sk-ant-"):
        return "claude"
    if key.startswith("sk-"):
        return "openai"
    if key.startswith("AIza") or key.startswith("AQ."):
        return "gemini"
    return None


def find_keys_in_text(text: str) -> dict:
    """Keys pasted anywhere in a text, even if the rest of the file is broken."""
    found = {}
    joined = re.sub(r"(%s)\s*\n\s*([A-Za-z0-9_\-.]{8,})" % KEY_PATTERN, r"\1\2", text)  # key split over lines
    for k in re.findall(r"(?:sk-[A-Za-z0-9_\-]{20,}|AIza[A-Za-z0-9_\-]{20,}|"
                        r"(?<![A-Za-z0-9])AQ\.[A-Za-z0-9_\-.]{20,})", joined):
        k = k.rstrip(".")
        found.setdefault(PROVIDER_FIELD[key_provider(k)], k)
    return found


def hide_keys(text: str) -> str:
    text = re.sub(r"sk-[A-Za-z0-9_\-*]{4,}", "sk-...", text)
    text = re.sub(r"(?<![A-Za-z0-9])AQ\.[A-Za-z0-9_\-.*]{4,}", "AQ....", text)
    return re.sub(r"AIza[A-Za-z0-9_\-*]{4,}", "AIza...", text)


def _repair(text: str) -> str:
    t = text.lstrip("﻿")
    t = t.replace("“", '"').replace("”", '"').replace("„", '"').replace("″", '"')
    t = t.replace("‘", "'").replace("’", "'")
    t = t.replace(" ", " ")
    # a key pasted with line breaks or spaces inside its quotes
    for field in KEY_FIELDS:
        t = re.sub(r'("%s"\s*:\s*")([A-Za-z0-9_\-.\s]*)(")' % field,
                   lambda m: m.group(1) + clean_key(m.group(2)) + m.group(3), t)
        # a key pasted without quotes, or with a quote mark lost on one side
        t = re.sub(r'("%s"\s*:\s*)"?(%s)"?' % (field, KEY_PATTERN), r'\1"\2"', t)
    t = re.sub(r",(\s*[}\]])", r"\1", t)                         # trailing comma
    t = re.sub(r'("|\d|true|false|null|\]|\})(\s*\n\s*")', r"\1,\2", t)   # missing comma at line end
    t = re.sub(r",\s*,", ",", t)                                 # double comma
    return t


def parse_settings_text(text: str) -> tuple[dict, bool]:
    """Read settings, forgiving common hand-edit slips. Returns (settings, was_repaired)."""
    text = text.lstrip("﻿")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data, False
    except json.JSONDecodeError:
        pass
    fixed = _repair(text)
    try:
        data = json.loads(fixed)
        if isinstance(data, dict):
            return data, True
        raise SettingsMistake(1, "the settings must start with { and end with }")
    except json.JSONDecodeError as exc:
        lines = text.splitlines()
        n = min(max(exc.lineno, 1), max(len(lines), 1))
        snippet = hide_keys(lines[n - 1].strip())[:60] if lines else ""
        what = {
            "Expecting ',' delimiter": "a comma is missing",
            "Expecting property name enclosed in double quotes": "a name is missing its quote marks",
            "Expecting ':' delimiter": "a colon : is missing",
            "Unterminated string starting at": "a quote mark \" is missing",
            "Expecting value": "a value or quote mark is missing",
            "Invalid control character at": "there's a line break inside quote marks",
            "Extra data": "there's extra text after the last }",
        }.get(exc.msg, "something there doesn't look right")
        raise SettingsMistake(n, f"line {n} ({snippet}): {what}") from None


# ------------------------------------------------------------- settings ----
OLD_WAKE_PHRASES = {"wake up daddy is home", "wake up daddy's home", "wake up daddy is home jarvis",
                    "hey jarvis wake up"}


def migrate_settings(values: dict, defaults: dict) -> dict:
    """Old defaults the user never changed become the new ones (the new wake phrase, a slightly
    longer pause so Jarvis doesn't cut you off)."""
    if normalize(str(values.get("wake_phrase") or "")) in OLD_WAKE_PHRASES:
        values["wake_phrase"] = defaults.get("wake_phrase", "hey jarvis")
    if values.get("end_of_speech_pause") in (0.6, 0.8) and "end_of_speech_pause" in defaults:
        values["end_of_speech_pause"] = defaults["end_of_speech_pause"]
    if values.get("boot_seconds") == 5 and "boot_seconds" in defaults:   # the longer, big-bang show
        values["boot_seconds"] = defaults["boot_seconds"]
    return values


class Settings:
    """Loads settings.json and reloads it when the file changes."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.mtime = 0.0
        self.error: str | None = None
        self.defaults = json.loads(DEFAULT_SETTINGS_FILE.read_text(encoding="utf-8"))
        if not SETTINGS_FILE.exists():
            SETTINGS_FILE.write_text(DEFAULT_SETTINGS_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        self.reload(force=True)

    def reload(self, force: bool = False) -> bool:
        """Returns True if settings changed."""
        try:
            mtime = SETTINGS_FILE.stat().st_mtime
        except OSError:
            mtime = 0.0
        if not force and mtime == self.mtime:
            return False
        self.mtime = mtime
        merged = dict(self.defaults)
        self.salvaged_key = False
        try:
            text = SETTINGS_FILE.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            text = "{}"
        try:
            user, repaired = parse_settings_text(text)
            merged.update(user)
            self.error = None
            if repaired:                      # small slip fixed: save the tidy version
                log.info("settings.json had a small mistake; fixed it")
                try:
                    SETTINGS_FILE.with_name("settings (before fix).json").write_text(text, encoding="utf-8")
                    SETTINGS_FILE.write_text(json.dumps(user, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    self.mtime = SETTINGS_FILE.stat().st_mtime
                except OSError:
                    pass
        except SettingsMistake as exc:  # still unreadable after a hand edit
            self.error = exc.plain
            keys = find_keys_in_text(text)
            merged.update(keys)               # use a pasted key even if the rest is broken
            self.salvaged_key = bool(keys)
            log.warning("settings.json has a mistake, using defaults: %s", exc.plain)
        migrate_settings(merged, self.defaults)
        self.data = merged
        return True

    def __getitem__(self, key):
        return self.data.get(key, self.defaults.get(key))

    def get(self, key, default=None):
        return self.data.get(key, default)


# -------------------------------------------------------- text helpers ----
_NUM_WORDS = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5"}


def normalize(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9' ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def matches_phrase(heard: str, phrase: str, threshold: float = 0.7) -> bool:
    """Fuzzy, order-aware match of a spoken phrase inside what was heard.

    Speech recognisers often mishear a word or two ("wake up daddy his home"),
    so we count how many words of the phrase appear in order with a close
    spelling, and accept the phrase when most of them do.
    """
    want = normalize(phrase).split()
    got = normalize(heard).split()
    if not want or not got:
        return False
    hits, pos = 0, 0
    for w in want:
        best_i, best = -1, 0.0
        for i in range(pos, len(got)):
            s = _similar(w, got[i])
            if s > best:
                best_i, best = i, s
        if best >= 0.75:
            hits += 1
            pos = best_i + 1
    return hits / len(want) >= threshold


def find_hotword(heard: str, sound_alikes: list[str]) -> tuple[bool, str]:
    """Is the hotword in the sentence? Returns (found, rest_of_sentence)."""
    words = normalize(heard).split()
    alikes = [normalize(a) for a in sound_alikes if a]
    for i, w in enumerate(words):
        candidates = [w]
        if i + 1 < len(words) and len(w) <= 4 and len(words[i + 1]) <= 4 and w not in ("you", "hey", "the"):
            candidates.append(w + words[i + 1])          # "jar vis" -> "jarvis"
        for j, cand in enumerate(candidates):
            if any(cand == a or (len(a) >= 5 and _similar(cand, a) >= 0.8) for a in alikes):
                fillers = {"hey", "hi", "hello", "ok", "okay", "yo", "oh", "please", "um", "uh"}
                before = [x for x in words[:i] if x not in fillers]
                after = words[i + 1 + j:]
                while after and after[0] in fillers:
                    after = after[1:]
                return True, " ".join(before + after)
    return False, ""


def best_name_match(name: str, choices: list[str], loose: bool = False) -> str | None:
    name = normalize(name)
    for prefix in ("the ", "my ", "up "):
        if name.startswith(prefix):
            name = name[len(prefix):]
    name = re.sub(r"\s+(app|application|for me|please|now)$", "", name).strip()
    if not name:
        return None
    lowered = {normalize(c): c for c in choices}
    if name in lowered:
        return lowered[name]
    close = difflib.get_close_matches(name, list(lowered), n=1, cutoff=0.72)
    if close:
        return lowered[close[0]]
    if not loose:
        return None
    # "premiere pro" -> "adobe premiere pro": every word you said is in the app's name, in order
    said = name.split()
    best = None
    for low in lowered:
        have = low.split()
        pos, ok = 0, True
        for w in said:
            try:
                pos = have.index(w, pos) + 1
            except ValueError:
                ok = False
                break
        if ok and (best is None or len(have) < len(best.split())):
            best = low
    return lowered[best] if best else None


def spoken_time(now: _dt.datetime | None = None) -> str:
    now = now or _dt.datetime.now()
    hour = now.hour % 12 or 12
    ampm = "AM" if now.hour < 12 else "PM"
    if now.minute == 0:
        return f"{hour} {ampm}"
    return f"{hour}:{now.minute:02d} {ampm}"


def part_of_day(now: _dt.datetime | None = None) -> str:
    h = (now or _dt.datetime.now()).hour
    if 5 <= h < 12:
        return "Good morning"
    if 12 <= h < 17:
        return "Good afternoon"
    return "Good evening"


def clean_for_speech(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"[*_#`>|]+", "", text)
    text = re.sub(r"^\s*[-•]\s*", "", text, flags=re.M)
    text = re.sub(r"https?://\S+", "the link", text)
    return re.sub(r"\s+", " ", text).strip()


# ------------------------------------------------------- whose voice? ----
class Heard(str):
    """A sentence that was heard, plus the voice fingerprint of whoever said it."""

    spk: "list[float] | None" = None
    frames: int = 0
    conf: "float | None" = None       # how sure the hearing was, 0..1 (None: not known)
    engine: str = ""                  # "whisper" or "vosk"
    audio: "bytes | None" = None      # the sentence's sound, kept only until it is handled
    rate: int = 16000
    more: bool = False                # asleep: the wake phrase came with more words after it
    barged: bool = False              # said while interrupting Jarvis

    @classmethod
    def make(cls, text: str, spk=None, frames: int = 0) -> "Heard":
        h = cls(text)
        h.spk = spk
        h.frames = int(frames or 0)
        return h


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class VoicePrint:
    """The owner's voice, learned once from a few phrases. Kept only in voiceprint.json on this laptop."""

    MIN_FRAMES = 60            # about 0.6 s of speech; shorter clips give unreliable fingerprints
    MARGIN = {"relaxed": 0.18, "normal": 0.10, "strict": 0.03}

    def __init__(self, path: Path) -> None:
        self.path = path
        self.mean: list[float] | None = None
        self.auto_threshold = 0.5
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.mean = [float(x) for x in data["mean"]]
            self.auto_threshold = float(data.get("threshold", 0.5))
        except Exception:
            pass

    @property
    def enrolled(self) -> bool:
        return bool(self.mean)

    @staticmethod
    def _average(vectors: list[list[float]]) -> list[float]:
        n = len(vectors)
        return [sum(v[i] for v in vectors) / n for i in range(len(vectors[0]))]

    def learn(self, vectors: list[list[float]]) -> None:
        """Save the average fingerprint, and how close the owner's own samples were to it."""
        self.mean = self._average(vectors)
        own = []
        for i, v in enumerate(vectors):          # leave-one-out: how alike are his own phrases?
            rest = vectors[:i] + vectors[i + 1:]
            own.append(_cosine(v, self._average(rest)) if rest else 1.0)
        self.auto_threshold = min(own)
        self.path.write_text(json.dumps({"mean": self.mean, "threshold": self.auto_threshold,
                                         "samples": len(vectors),
                                         "learned": _dt.datetime.now().isoformat(timespec="seconds")}),
                             encoding="utf-8")

    def forget(self) -> None:
        self.mean = None
        self.path.unlink(missing_ok=True)

    def threshold(self, strictness: str) -> float:
        margin = self.MARGIN.get(str(strictness or "normal").lower(), 0.10)
        return max(0.25, min(0.75, self.auto_threshold - margin))

    def score(self, spk) -> float:
        return _cosine(spk, self.mean) if self.mean and spk else 0.0


# ------------------------------------------------------------- AI keys ----
KEY_FILE = ROOT / "Paste your key here.txt"
GEMINI_MODEL = "gemini-3.8-flash"     # has a free tier in Google AI Studio
# Every model with a free tier on Google AI Studio's pricing page (Dec 2026), in the order to try them
GEMINI_FREE_MODELS = ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.1-flash-lite",
                      "gemini-2.5-flash-lite", "gemini-3-flash-preview", "gemini-4-hydrogen")
GEMINI_BACKUP_MODELS = GEMINI_FREE_MODELS[1:]
GEMINI_BUSY_CODES = (500, 502, 503, 504, 529)
GEMINI_STATE_FILE = ROOT / "gemini_state.json"     # last model that worked, and models out of free questions


class GeminiLimit(Exception):
    """Every free Gemini model said no. kind: 'busy' (servers overloaded), 'minute' (too many
    questions this minute), 'day' (today's free questions used up)."""

    def __init__(self, kind: str, wait_seconds: float | None = None) -> None:
        super().__init__(f"Gemini free tier: {kind}")
        self.kind = kind
        self.wait_seconds = wait_seconds


def gemini_busy(exc: Exception) -> bool:
    """Google's servers are overloaded or slow (worth waiting and retrying, or another model)."""
    return _status(exc) in GEMINI_BUSY_CODES or "Timeout" in type(exc).__name__


def gemini_limit(exc: Exception) -> tuple[str | None, float | None]:
    """What kind of 'no' this is: ('busy'|'minute'|'day'|None, seconds Google asks us to wait)."""
    if gemini_busy(exc):
        return "busy", None
    if _status(exc) != 429:
        return None, None
    try:
        text = json.dumps(getattr(exc, "details", None) or {})
    except (TypeError, ValueError):
        text = ""
    text += " " + str(exc)
    ids = re.findall(r"quotaId['\"]?\s*[:=]\s*['\"]([^'\"]+)", text)
    m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"](\d+(?:\.\d+)?)s", text)
    delay = float(m.group(1)) if m else None
    if any("PerDay" in q for q in ids):
        return "day", delay
    return "minute", delay


def free_quota_reset(now: _dt.datetime | None = None) -> _dt.datetime:
    """When Google's free daily questions come back: midnight Pacific time, as laptop local time."""
    now_utc = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)

    def pacific_offset(day: _dt.date) -> int:          # US daylight time: 2nd Sunday March to 1st Sunday Nov
        march = _dt.date(day.year, 3, 8)
        nov = _dt.date(day.year, 11, 1)
        start = march + _dt.timedelta(days=(6 - march.weekday()) % 7)
        end = nov + _dt.timedelta(days=(6 - nov.weekday()) % 7)
        return -7 if start <= day < end else -8

    pac_today = (now_utc + _dt.timedelta(hours=pacific_offset(now_utc.date()))).date()
    tomorrow = pac_today + _dt.timedelta(days=1)
    reset_utc = _dt.datetime.combine(tomorrow, _dt.time(0), _dt.timezone.utc) - _dt.timedelta(
        hours=pacific_offset(tomorrow))
    return reset_utc.astimezone()


def clock(dt: _dt.datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def call_gemini(models, call, wait=None, budget: float = 25.0, skip=None):
    """Run call(model) on each model in turn until one answers. A busy model gets one more try
    after 2 seconds; a model over its per-minute limit is retried if Google asks for a short wait;
    a model that is retired or out of today's free questions is skipped.
    Returns (model, result). Raises GeminiLimit when every model said no, with the reason."""
    wait = wait or time.sleep
    start, reasons, delays, last = time.monotonic(), {}, [], None
    for model in models:
        if skip and model in skip:
            reasons[model] = "day"
            continue
        for attempt in range(2):
            try:
                return model, call(model)
            except Exception as exc:
                if _status(exc) == 404:
                    last = exc
                    break
                kind, delay = gemini_limit(exc)
                if kind is None:
                    raise
                last, reasons[model] = exc, kind
                if delay:
                    delays.append(delay)
                log.info("Gemini model %s said no: %s (%s)", model, kind, _status(exc) or type(exc).__name__)
                if kind == "day" or attempt == 1 or time.monotonic() - start > budget:
                    break
                pause = 2.0 if kind == "busy" else (delay if delay and delay <= 6 else None)
                if pause is None:
                    break
                wait(pause)
        if time.monotonic() - start > budget:
            break
    if not reasons:
        raise last if last else RuntimeError("no Gemini model to try")
    kinds = set(reasons.values())
    if kinds == {"day"}:
        raise GeminiLimit("day")
    if "minute" in kinds:
        raise GeminiLimit("minute", max(delays) if delays else None)
    raise GeminiLimit("busy")
KEY_FILE_TEMPLATE = (
    "Paste your ChatGPT, Claude or Google AI Studio (Gemini) key on the empty line below.\n"
    "Then press Ctrl+S to save, and close this file.\n"
    "Jarvis picks it up within a few seconds, keeps it in its settings, and empties this file again.\n"
    "\n"
    "\n"
)


def write_settings_values(updates: dict) -> bool:
    """Change a few settings safely. Returns True if a broken settings file had to be replaced
    (a copy is kept as 'settings (broken copy).json')."""
    defaults = json.loads(DEFAULT_SETTINGS_FILE.read_text(encoding="utf-8"))
    replaced = False
    try:
        text = SETTINGS_FILE.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        text = ""
    try:
        data, _ = parse_settings_text(text) if text.strip() else (dict(defaults), False)
    except SettingsMistake:
        SETTINGS_FILE.with_name("settings (broken copy).json").write_text(text, encoding="utf-8")
        data = dict(defaults)
        data.update(find_keys_in_text(text))
        replaced = True
    data.update(updates)
    SETTINGS_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return replaced


def save_key(key: str) -> tuple[str, bool]:
    """Store a key in the right place and switch Jarvis to that AI. Returns (brand, replaced_broken_file)."""
    key = clean_key(key)
    which = key_provider(key) or "openai"
    choice = {"claude": "claude", "openai": "chatgpt", "gemini": "gemini"}[which]
    return BRAND[which], write_settings_values({PROVIDER_FIELD[which]: key, "ai_provider": choice})


def check_key_shape(key: str) -> str | None:
    """Plain-words problem with how a key looks, or None if it looks right."""
    if not key:
        return "The box is empty. Paste your key first."
    if key_provider(key) is None:
        return ("That doesn't look like an AI key. ChatGPT keys start with sk-, Claude keys start "
                "with sk-ant-, and Google AI Studio (Gemini) keys start with AQ. or AIza.")
    if len(key) < 30:
        return "That key looks too short. It may not have been copied whole. Copy it again."
    return None


def test_ai_key(key: str, settings=None) -> tuple[bool, str]:
    """Make one tiny request (costs a tiny fraction of a cent) to see if the key works."""
    key = clean_key(key)
    problem = check_key_shape(key)
    if problem:
        return False, problem
    get = (lambda k, d: (settings[k] if settings is not None else None) or d)
    if key_provider(key) == "claude":
        try:
            import anthropic

            client = anthropic.Anthropic(api_key=key, max_retries=0, timeout=30)
            client.messages.create(model=get("claude_model", "claude-opus-5-5"), max_tokens=16,
                                   messages=[{"role": "user", "content": "Say OK."}])
            return True, "Key works. Jarvis will use Claude."
        except Exception as exc:
            return False, _key_problem(exc, "Claude", "console.anthropic.com")
    if key_provider(key) == "gemini":
        try:
            from google import genai
            from google.genai import errors as gerrors

            client = genai.Client(api_key=key, http_options={"timeout": 30_000})
            first = get("gemini_model", GEMINI_MODEL)
            models = list(dict.fromkeys([first] + list(GEMINI_FREE_MODELS)))
            try:
                call_gemini(models, lambda m: client.models.generate_content(model=m, contents="Say OK."),
                            budget=40.0)
            except gerrors.ClientError as exc:
                if getattr(exc, "code", None) != 404:
                    raise
                next(iter(client.models.list()), None)   # the model names are old, but the key itself works
            return True, "Key works. Jarvis will use Gemini."
        except Exception as exc:
            return False, _key_problem(exc, "Gemini", "aistudio.google.com")
    try:
        import openai

        client = openai.OpenAI(api_key=key, max_retries=0, timeout=30)
        try:
            client.responses.create(model=get("openai_model", "gpt-5.4-mini"), input="Say OK.",
                                    max_output_tokens=16)
        except openai.NotFoundError:
            client.models.list()              # the model name is old, but the key itself works
        return True, "Key works. Jarvis will use ChatGPT."
    except Exception as exc:
        return False, _key_problem(exc, "ChatGPT", "platform.openai.com")


def _status(exc: Exception):
    status = getattr(exc, "status_code", None)
    if status is None and isinstance(getattr(exc, "code", None), int):
        status = exc.code                     # Google's errors
    return status


def _bad_google_key(exc: Exception) -> bool:
    text = str(exc)
    return "API_KEY_INVALID" in text or "API key not valid" in text or "API key expired" in text


def _key_problem(exc: Exception, brand: str, site: str) -> str:
    kind, status = type(exc).__name__, _status(exc)
    text = hide_keys(str(exc)).lower()
    log.info("%s key test failed: %s (%s)", brand, kind, status)
    if brand == "Gemini" and "API_KEY_SERVICE_BLOCKED" in str(exc):
        return ("Google has switched off the Gemini service for this key's project. In AI Studio, "
                "create a new key in a new project and paste that one.")
    if brand == "Gemini" and "ACCESS_TOKEN_TYPE_UNSUPPORTED" in str(exc):
        return ("Google didn't accept this kind of key here. In AI Studio, delete this key, "
                "create a new one and paste it again.")
    if brand == "Gemini" and _bad_google_key(exc):
        return f"That Gemini key isn't right. Copy it again from {site} > Get API key, and paste the whole key."
    if brand == "Gemini" and ("location is not supported" in text or "region" in text and status == 400):
        return "Google says its AI Studio isn't offered where you are, so this key can't be used here."
    if isinstance(exc, GeminiLimit) or (brand == "Gemini" and gemini_busy(exc)):
        kind = getattr(exc, "kind", "busy")
        start = "Your key is saved, and Google didn't reject it. "
        if kind == "day":
            return start + (f"But today's free Gemini questions are used up. They come back at "
                            f"{clock(free_quota_reset())} your time.")
        if kind == "minute":
            return start + "But Google allows only a few free questions a minute. Wait one minute, then click Save and test again."
        return start + "But Google's free Gemini servers are busy right now. Wait a few minutes, then click Save and test again."
    if brand == "Gemini" and status == 429:
        return ("The key is right, but Google's free daily limit is used up for now. "
                "It resets later, or you can turn on billing in AI Studio.")
    if status == 401 or "Authentication" in kind:
        return f"That {brand} key isn't right. Copy it again from {site} > API keys, and paste the whole key."
    if "quota" in text or "credit" in text or "billing" in text or status == 402:
        return f"The key is right, but the account has no credit yet. Add some credit on {site} > Billing."
    if status == 403 or "PermissionDenied" in kind:
        return f"The key is right, but it isn't allowed to use this AI. On {site}, check the key's permissions."
    if status == 429:
        return "The key is right, but too many requests went through just now. Try again in a minute."
    if "Connection" in kind or "Timeout" in kind:
        return "I couldn't reach the internet to check the key. The key is saved; I'll try it when you ask something."
    return f"{brand} gave an unexpected answer ({kind}). The key is saved; try asking Jarvis something."


def read_key_file() -> str | None:
    """A key pasted into 'Paste your key here.txt', if any. Empties the file again."""
    try:
        text = KEY_FILE.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    keys = find_keys_in_text(text)
    key = keys.get("openai_api_key") or keys.get("gemini_api_key") or keys.get("anthropic_api_key")
    if not key:
        return None
    KEY_FILE.write_text(KEY_FILE_TEMPLATE, encoding="utf-8")
    return key


def ensure_key_file() -> None:
    if not KEY_FILE.exists():
        try:
            KEY_FILE.write_text(KEY_FILE_TEMPLATE, encoding="utf-8")
        except OSError:
            pass


# ----------------------------------------------------------------- voice ----
_online = {"at": -999.0, "ok": True}


JARVIS_VERSION = "V17.3 (Dec 16)"

ONLINE_CHECK_HOSTS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("www.google.com", 443),
                      ("generativelanguage.googleapis.com", 443), ("api.openai.com", 443))


def is_online(max_age: float = 20.0) -> bool:
    """Is there internet? Several places are tried at the same time (some networks block one or
    two of them, and a busy connection can be slow), so one slow reply never makes Jarvis think
    he's offline. 'Online' is remembered for a while; 'offline' only for a few seconds."""
    now = time.monotonic()
    keep = max_age if _online["ok"] else min(max_age, 3.0)
    if now - _online["at"] < keep:
        return _online["ok"]
    import socket

    reached, tried = [], []
    finished = threading.Event()

    def try_one(host, port):
        try:
            socket.create_connection((host, port), timeout=2.0).close()
            reached.append(host)
        except OSError:
            pass
        finally:
            tried.append(host)
            if reached or len(tried) == len(ONLINE_CHECK_HOSTS):
                finished.set()

    for host, port in ONLINE_CHECK_HOSTS:
        threading.Thread(target=try_one, args=(host, port), daemon=True).start()
    finished.wait(2.5)
    ok = bool(reached)
    _online.update(at=time.monotonic(), ok=ok)
    if not ok:
        log.info("internet check: none of %d places answered", len(ONLINE_CHECK_HOSTS))
    return ok


def mark_online() -> None:
    """Something just reached the internet (the AI, the online voice): no need to check."""
    _online.update(at=time.monotonic(), ok=True)


class Voice:
    """Speaks with a British neural voice (internet), or the built-in
    Windows voice when offline. Feeds the orb with how loud each moment is."""

    def __init__(self, settings: Settings, ears: "Ears | None" = None, orb=None) -> None:
        self.settings = settings
        self.ears = ears
        self.orb = orb
        self._local_engine = None
        self.lock = threading.Lock()
        self.stop_now = threading.Event()     # set when you start talking over Jarvis
        self.was_interrupted = False
        self.unsaid = ""                      # V17: what was left when you cut in, for "continue"

    def say(self, text: str) -> None:
        text = clean_for_speech(text)
        if not text:
            return
        log.info("JARVIS: %s", text)
        if self._opt("windows_voice_only") is True or (not self.all_cached(text) and not is_online()):
            self.speak(text, lambda: self._say_local(text))           # no internet: no waiting
            return
        self.speak(text, lambda: self._say_neural(text), lambda: self._say_local(text))

    def _opt(self, name: str):
        try:
            return self.settings[name]
        except (KeyError, TypeError):
            return None

    def all_cached(self, text: str) -> bool:
        """Is every sentence of this line already on the laptop, ready to play at once?"""
        try:
            return all(len(p) <= 90 and self._cache_path(p).exists() for p in self.pieces(clean_for_speech(text)))
        except Exception:
            return False

    def warm(self, text: str) -> None:
        """Make a line in the background so it's instant next time."""
        def make():
            try:
                for p in self.pieces(clean_for_speech(text)):
                    if len(p) <= 90 and not self._cache_path(p).exists():
                        self.synth(p)
            except Exception:
                pass
        threading.Thread(target=make, daemon=True).start()

    def can_be_interrupted(self) -> bool:
        return bool(self.ears) and hasattr(self.ears, "start_talking") and self.settings["let_me_interrupt"] is not False \
            and not getattr(self.ears, "sleeping", False)

    def interrupt(self) -> None:
        """You started talking: stop at once."""
        self.stop_now.set()
        engine = self._local_engine
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass

    def speak(self, text: str, online, offline=None) -> bool:
        """Play something spoken; returns True if you interrupted it."""
        with self.lock:
            self.stop_now.clear()
            self.was_interrupted = False
            self.unsaid = text if isinstance(text, str) else ""
            listening = self.can_be_interrupted()
            if self.ears:
                if listening:
                    self.ears.start_talking(text, self.interrupt)
                else:
                    self.ears.mute(True)
            if self.orb:
                self.orb.set_mode("speaking")
            try:
                try:
                    online()
                except Exception as exc:
                    if offline is None or self.stop_now.is_set():
                        raise
                    log.warning("Online voice unavailable (%s); using Windows voice", exc)
                    try:
                        offline()
                    except Exception:
                        log.exception("Windows voice failed too")
            except Exception:
                log.exception("couldn't play that")
            finally:
                if self.orb:
                    self.orb.set_mode("listening")
                    self.orb.set_level(0.0)
                if self.ears:
                    if listening:
                        self.was_interrupted = self.ears.stop_talking() or self.stop_now.is_set()
                    else:
                        time.sleep(0.25)
                        self.ears.mute(False)
            return self.was_interrupted

    def _cache_path(self, text: str, rate: str | None = None, pitch: str | None = None) -> Path:
        import hashlib

        tag = f"{self.settings['voice']}|{rate or self.settings['voice_speed']}|" \
              f"{pitch or self.settings['voice_pitch']}|{text}"
        return VOICE_CACHE_DIR / (hashlib.sha1(tag.encode("utf-8")).hexdigest() + ".pcm")

    def synth(self, text: str, rate: str | None = None, pitch: str | None = None):
        """16-bit mono samples at 24 kHz for a piece of text. Short, common lines are kept on disk,
        so "Just a sec, sir" plays instantly the next time."""
        from array import array

        cached = self._cache_path(text, rate, pitch) if len(text) <= 90 else None
        if cached is not None and cached.exists():
            samples = array("h")
            samples.frombytes(cached.read_bytes())
            return samples
        import edge_tts
        import miniaudio

        comm = edge_tts.Communicate(
            text,
            self.settings["voice"],
            rate=rate or self.settings["voice_speed"],
            pitch=pitch or self.settings["voice_pitch"],
            connect_timeout=5,
            receive_timeout=20,
        )
        mp3 = bytearray()
        for chunk in comm.stream_sync():
            if chunk.get("type") == "audio":
                mp3.extend(chunk["data"])
        if not mp3:
            raise RuntimeError("no audio returned")
        mark_online()
        decoded = miniaudio.decode(bytes(mp3), output_format=miniaudio.SampleFormat.SIGNED16,
                                   nchannels=1, sample_rate=24000)
        if cached is not None:
            try:
                VOICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(decoded.samples.tobytes())
                files = sorted(VOICE_CACHE_DIR.glob("*.pcm"), key=lambda f: f.stat().st_mtime)
                for old in files[:-400]:                 # keep the cache small
                    old.unlink(missing_ok=True)
            except OSError:
                pass
        return decoded.samples

    def prewarm(self, lines: list[str]) -> None:
        """Make the everyday lines ready in advance (runs in the background)."""
        for line in lines:
            try:
                text = clean_for_speech(line)
                if text and not self._cache_path(text).exists():
                    self.synth(text)
            except Exception:
                return                                       # offline: try another time

    @staticmethod
    def pieces(text: str) -> list[str]:
        """Sentences, so the first one can be spoken while the next is still being made."""
        parts = [p.strip() for p in re.split(r"(?<=[.!?;])\s+", text) if p.strip()]
        out: list[str] = []
        for part in parts:
            if out and (len(out[-1]) < 25 or len(part) < 12):
                out[-1] = f"{out[-1]} {part}"
            else:
                out.append(part)
        return out or [text]

    def _say_neural(self, text: str) -> None:
        parts = self.pieces(text)
        ready: "queue.Queue" = queue.Queue()

        def make():
            for part in parts:
                try:
                    ready.put(self.synth(part))
                except Exception as exc:
                    ready.put(exc)
                    return
            ready.put(None)

        threading.Thread(target=make, daemon=True).start()
        spoken = 0
        try:
            first_wait = max(0.5, float(self._opt("online_voice_wait_seconds") or 2.5))
        except (TypeError, ValueError):
            first_wait = 2.5
        while True:
            if self.stop_now.is_set():
                # from the sentence you cut into, so "continue" picks up where you stopped it
                self.unsaid = " ".join(parts[max(0, spoken - 1):])
                return
            try:
                item = ready.get(timeout=first_wait if not spoken else 30)
            except queue.Empty:
                item = TimeoutError("the online voice is slow")   # the Windows voice says it now
            if item is None:
                self.unsaid = ""
                return
            if isinstance(item, Exception):
                if not spoken:
                    raise item
                log.warning("Online voice stopped part-way (%s); finishing with the Windows voice", item)
                try:
                    self._say_local(" ".join(parts[spoken:]))
                except Exception:
                    log.exception("Windows voice failed too")
                return
            self.play_pcm(item, 24000)
            spoken += 1

    def play_raw(self, samples, rate: int) -> None:
        """Play a sound effect (no orb movement)."""
        import sounddevice as sd

        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16") as out:
            out.write(samples.tobytes())

    def play_pcm(self, samples, rate: int) -> None:
        """Play 16-bit mono samples in small pieces so the orb can move with each syllable."""
        import sounddevice as sd

        step = rate // 30
        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", latency="low") as out:
            for i in range(0, len(samples), step):
                if self.stop_now.is_set():           # you started talking: stop mid-word
                    break
                piece = samples[i:i + step]
                if self.orb:
                    self.orb.set_level(loudness(piece))
                out.write(piece.tobytes())
            else:
                out.write(b"\x00\x00" * (rate // 10))     # short tail so the last word isn't clipped
        if self.orb:
            self.orb.set_level(0.0)

    NODS = ["Mm hmm."]

    def backchannel(self) -> None:
        """A quiet "Mm hmm" while you talk, so you know Jarvis is following. Never blocks, never
        waits for the internet: only a line already made is played."""
        if self.lock.locked() or self.settings["listening_sounds"] is False:
            return
        line = random.choice(self.NODS)
        path = self._cache_path(line)
        if not path.exists():
            return
        from array import array

        samples = array("h")
        samples.frombytes(path.read_bytes())
        quiet = array("h", (int(v * 0.45) for v in samples))
        threading.Thread(target=self._play_quietly, args=(quiet,), daemon=True).start()

    def _play_quietly(self, samples) -> None:
        try:
            self.play_raw(samples, 24000)
        except Exception:
            pass

    def sing(self, words: str) -> None:
        """Chants `words` to a short royal melody over a brass fanfare (a sung style made from the
        speaking voice: it can't truly sing)."""
        import sing

        log.info("JARVIS (sings): %s", words)

        def online():
            song = sing.make_song(words, self.synth, fanfare=self.settings["song_fanfare"] is not False)
            self.play_pcm(song, sing.RATE)

        def offline():
            if self.settings["song_fanfare"] is not False:
                self.play_pcm(sing.fanfare(2.4), sing.RATE)
            if not self.stop_now.is_set():
                self._say_local(words)

        self.speak(words, online, offline)

    def _say_local(self, text: str) -> None:
        import pyttsx3

        if self._local_engine is None:
            engine = pyttsx3.init()
            for v in engine.getProperty("voices"):
                desc = f"{v.name} {getattr(v, 'id', '')}".lower()
                if "george" in desc or "en-gb" in desc or "united kingdom" in desc or "hazel" in desc:
                    engine.setProperty("voice", v.id)
                    if "george" in desc:
                        break
            engine.setProperty("rate", 175)
            self._local_engine = engine
        stop = threading.Event()
        if self.orb:
            def wobble():                      # no audio data from Windows' voice, so fake a lively level
                while not stop.is_set():
                    self.orb.set_level(random.uniform(0.15, 0.75))
                    time.sleep(0.09)
            threading.Thread(target=wobble, daemon=True).start()
        try:
            self._local_engine.say(text)
            self._local_engine.runAndWait()
        finally:
            stop.set()


def loudness(samples) -> float:
    """0..1 loudness of a short piece of 16-bit audio."""
    n = len(samples)
    if not n:
        return 0.0
    total = 0
    for i in range(0, n, 4):                 # every 4th sample is plenty
        v = samples[i]
        total += v * v
    rms = math.sqrt(total / ((n + 3) // 4)) / 32768.0
    return max(0.0, min(1.0, rms * 4.5))

FILLER_SOUNDS = {"mm", "hmm", "hm", "mhm", "mmm", "uh", "um", "huh", "ah", "unk"}
STOP_WORDS = {"stop", "wait", "jarvis", "enough", "hold", "pause", "quiet", "shut", "listen", "sorry", "no"}
_INTERRUPT_LEVELS = {"low": (3, 2.0), "normal": (2, 1.5), "high": (1, 1.2)}


def strip_fillers(text: str) -> str:
    """'mm hmm open chrome [unk]' -> 'open chrome' (Jarvis's own 'Mm hmm' can reach the microphone)."""
    words = [w for w in re.sub(r"[\[\]]", " ", text).split() if w.lower() not in FILLER_SOUNDS]
    return " ".join(words)


def interrupt_words(heard: str, jarvis_said: str) -> list[str]:
    """Words the microphone picked up that are not in what Jarvis is saying right now: those are yours."""
    said = set(normalize(jarvis_said).split())
    return [w for w in normalize(heard).split()
            if w not in said and w not in FILLER_SOUNDS and (len(w) > 2 or w in STOP_WORDS)]


def is_interruption(heard: str, jarvis_said: str, sensitivity: str = "normal") -> bool:
    new = interrupt_words(heard, jarvis_said)
    if any(w in STOP_WORDS for w in new):
        return True
    need, _ = _INTERRUPT_LEVELS.get(str(sensitivity or "normal").lower(), _INTERRUPT_LEVELS["normal"])
    return len(new) >= need


def wake_grammar(phrases: list[str], sound_alikes: list[str]) -> list[str]:
    """The few sentences Jarvis listens for while asleep. Hearing gets much sharper when the
    recogniser only has to choose between these and 'something else'."""
    out: list[str] = []

    def add(p: str) -> None:
        p = normalize(p)
        if p and p not in out:
            out.append(p)

    names = ["jarvis"] + [normalize(a) for a in sound_alikes if a and " " not in normalize(a)][:4]
    for p in phrases:
        add(p)
        for name in names[1:]:
            add(normalize(p).replace("jarvis", name))
    for name in names:
        add(f"hey {name}")
        add(f"hi {name}")
        add(f"okay {name}")
        add(f"hey {name} wake up")
        add(f"{name} wake up")
        add(f"wake up {name}")
        add(f"wake up daddy is home {name}")
    add("wake up daddy is home")
    add("wake up daddy's home")
    add("daddy is home")
    out.append("[unk]")
    return out


class MicBoost:
    """Turns a quiet microphone up (never down), smoothly, so soft speech is still caught clearly.
    V17: the level changes slowly (no jumps every tenth of a second) and loud peaks are softened
    instead of clipped, because both made the speech model guess."""

    MAX_AUTO = 3.0

    def __init__(self, setting="auto") -> None:
        self.setting = setting
        self.peak = 0.0                      # loudest recent speech, 0..1, slowly forgotten
        self.gain = 1.0

    def gain_for(self, level: float) -> float:
        s = self.setting
        if s in (None, False, "off", 0, "0"):
            return 1.0
        if s not in ("auto", True):
            try:
                return max(1.0, min(6.0, float(s)))
            except (TypeError, ValueError):
                return 1.0
        self.peak = max(level, self.peak * 0.998)
        if self.peak > 0.02:                 # only once someone has spoken; ignore silence and hiss
            target = max(1.0, min(self.MAX_AUTO, 0.25 / self.peak))
            step = 0.08 if target > self.gain else 0.25        # up slowly, down quickly
            self.gain += (target - self.gain) * step
        return self.gain

    @staticmethod
    def _soft(v: float) -> int:
        a = abs(v)
        if a <= 24000:
            return int(v)
        a = min(32767.0, 24000 + (a - 24000) * 0.25)          # soften peaks instead of clipping
        return int(a if v > 0 else -a)

    def apply(self, data: bytes) -> bytes:
        from array import array

        samples = array("h")
        samples.frombytes(data)
        level = 0.0
        if len(samples):
            level = max(abs(min(samples)), abs(max(samples))) / 32768.0
        g = self.gain_for(level)
        if g <= 1.01:
            return data
        soft = self._soft
        out = array("h", (soft(v * g) for v in samples))
        return out.tobytes()


def find_input_device(wanted) -> "int | None":
    """The microphone named in settings ('' = Windows' default): a number, or part of its name."""
    if wanted in (None, "", "default", "auto"):
        return None
    if isinstance(wanted, int) or str(wanted).strip().isdigit():
        return int(wanted)
    try:
        import sounddevice as sd

        for i, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) > 0 and str(wanted).lower() in str(d.get("name", "")).lower():
                return i
    except Exception:
        log.exception("couldn't list microphones")
    log.info("microphone %r not found; using the default one", wanted)
    return None


class Ears:
    """Hearing. Vosk (offline) listens for the wake phrases and tells when you start and stop talking;
    faster-whisper (offline, if installed) then hears the whole sentence. While Jarvis talks it keeps
    listening, so you can interrupt him.

    V17: one microphone stream that reopens itself after an error; a sentence ends on real quiet,
    not on a pause in the words; every sentence carries how sure the hearing was."""

    QUEUE_LIMIT = 300                       # 30 s of audio at most waiting to be heard

    def __init__(self, model_dir: Path, speaker_dir: Path | None = None, mic_boost="auto", device=None) -> None:
        import vosk

        vosk.SetLogLevel(-1)
        if not model_dir.exists():
            raise FileNotFoundError(f"speech model missing: {model_dir}")
        self.model = vosk.Model(str(model_dir))
        self.spk_model = None
        if speaker_dir and (speaker_dir / "final.ext.raw").exists():
            try:
                self.spk_model = vosk.SpkModel(str(speaker_dir))
            except Exception:
                log.exception("Voice recognition model failed to load; any voice will be answered")
        self._vosk = vosk
        self.q: "queue.Queue[bytes]" = queue.Queue(maxsize=self.QUEUE_LIMIT)
        self._muted = False
        self.boost = MicBoost(mic_boost)
        self.grammar: list[str] | None = None   # wake phrases, used while asleep
        self.sleeping = False
        self.backchannel = None                 # called for a quiet "Mm hmm" while you talk
        self.interrupt_sensitivity = "normal"
        self._talk: dict | None = None          # set while Jarvis is speaking
        self.rate = 16000
        self.device = find_input_device(device)
        self.quick_end = 1.0           # seconds of quiet before Jarvis stops waiting
        self.stream = None
        self._open_stream()
        self.new_recognizer()

    # --- the microphone
    def _open_stream(self) -> None:
        import sounddevice as sd

        try:
            self.stream = sd.RawInputStream(samplerate=16000, blocksize=1600, dtype="int16", channels=1,
                                            callback=self._callback, device=self.device)
            self.rate = 16000
        except Exception:
            info = sd.query_devices(self.device, kind="input") if self.device is not None \
                else sd.query_devices(kind="input")
            self.rate = int(info["default_samplerate"])
            self.stream = sd.RawInputStream(samplerate=self.rate, blocksize=self.rate // 10, dtype="int16",
                                            channels=1, callback=self._callback, device=self.device)
        self.stream.start()
        self.last_audio = time.monotonic()

    def _state(self) -> None:
        """Set up anything missing (older code and tests build Ears without __init__)."""
        d = self.__dict__
        d.setdefault("_seg", [])
        d.setdefault("_seg_results", [])
        d.setdefault("_partial", "")
        d.setdefault("_utt", None)
        d.setdefault("_preroll", collections.deque(maxlen=5))
        d.setdefault("_last_change", 0.0)
        d.setdefault("_last_loud", 0.0)
        d.setdefault("_talk_start", 0.0)
        d.setdefault("_last_nod", 0.0)
        d.setdefault("floor", hearing.NoiseFloor())
        d.setdefault("whisper", None)
        d.setdefault("wake_min_conf", 0.5)
        d.setdefault("_echo", ("", 0.0))
        d.setdefault("_barged", False)
        d.setdefault("rate", 16000)
        d.setdefault("last_audio", time.monotonic())
        d.setdefault("_last_health", 0.0)
        d.setdefault("_mic_errors", 0)
        d.setdefault("_last_error_log", 0.0)
        d.setdefault("last_hear_seconds", None)

    def _callback(self, indata, frames, t, status) -> None:
        self.last_audio = time.monotonic()
        if status:
            self._mic_errors = getattr(self, "_mic_errors", 0) + 1
            now = time.monotonic()
            if now - getattr(self, "_last_error_log", 0.0) > 30:
                self._last_error_log = now
                log.warning("microphone reported: %s", status)
        if self._muted:
            return
        data = bytes(indata)
        try:
            data = self.boost.apply(data)
        except Exception:
            pass
        talk = self._talk
        target = talk["q"] if talk is not None else self.q
        try:
            target.put_nowait(data)
        except queue.Full:                   # nobody is reading: drop the oldest audio, keep the newest
            try:
                target.get_nowait()
                target.put_nowait(data)
            except (queue.Empty, queue.Full):
                pass

    def health(self) -> None:
        """Called by the main loop: if the microphone has stopped (unplugged, or Windows switched
        devices), open it again."""
        self._state()
        now = time.monotonic()
        if now - self._last_health < 2 or self.stream is None:
            return
        self._last_health = now
        active = getattr(self.stream, "active", True)
        if active and now - self.last_audio < 4:
            return
        log.warning("the microphone stopped sending sound; opening it again")
        try:
            self.stream.close()
        except Exception:
            pass
        try:
            self._open_stream()
            log.info("microphone open again (%s)", "default" if self.device is None else self.device)
        except Exception as exc:
            if now - self._last_error_log > 30:
                self._last_error_log = now
                log.warning("couldn't open the microphone yet: %s", exc)

    def _recognizer(self, grammar: list[str] | None = None):
        rec = None
        if grammar:
            try:
                rec = self._vosk.KaldiRecognizer(self.model, self.rate, json.dumps(grammar))
            except Exception:
                log.info("this speech model can't focus on the wake phrases; listening normally")
                rec = None
        if rec is None:
            rec = self._vosk.KaldiRecognizer(self.model, self.rate)
        try:
            rec.SetWords(True)
        except Exception:
            pass
        if self.spk_model is not None:
            rec.SetSpkModel(self.spk_model)
        return rec

    def new_recognizer(self) -> None:
        self.rec = self._recognizer(self.grammar if self.sleeping else None)
        self._reset_sentence()

    def _reset_sentence(self) -> None:
        self._state()
        self._seg, self._seg_results, self._partial, self._utt = [], [], "", None
        self._barged = False

    def set_wake_phrases(self, phrases: list[str] | None) -> None:
        self.grammar = phrases or None
        if self.sleeping:
            self.new_recognizer()

    def set_sleeping(self, on: bool) -> None:
        if on != self.sleeping:
            self.sleeping = on
            self.new_recognizer()

    def mute(self, on: bool) -> None:
        self._muted = on
        if not on:
            self.flush()

    def flush(self) -> None:
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass
        self.new_recognizer()

    # --- interrupting: keep listening while Jarvis talks
    def start_talking(self, text: str, on_interrupt) -> None:
        """Jarvis is about to speak `text`. Listen meanwhile; call on_interrupt() if you start talking."""
        talk = {"q": queue.Queue(maxsize=self.QUEUE_LIMIT), "text": text, "rec": self._recognizer(),
                "stop": threading.Event(), "barged": False, "started": time.monotonic(), "levels": [],
                "kept": []}
        self._talk = talk

        def watch():
            need_x = _INTERRUPT_LEVELS.get(str(self.interrupt_sensitivity).lower(), _INTERRUPT_LEVELS["normal"])[1]
            while not talk["stop"].is_set():
                try:
                    data = talk["q"].get(timeout=0.1)
                except queue.Empty:
                    continue
                talk["kept"].append(data)
                level = loudness_bytes(data)
                talk["levels"].append(level)
                if len(talk["kept"]) > 100:          # the last 10 seconds are plenty
                    del talk["kept"][:20]
                    del talk["levels"][:20]
                rec = talk["rec"]
                if rec.AcceptWaveform(data):
                    heard = json.loads(rec.Result()).get("text", "")
                    talk["final"] = (talk.get("final", "") + " " + heard).strip()
                    partial = talk["final"]
                else:
                    partial = (talk.get("final", "") + " " + json.loads(rec.PartialResult()).get("partial", "")).strip()
                elapsed = time.monotonic() - talk["started"]
                if elapsed < 0.4 or not partial:
                    continue
                # your voice near the microphone is louder than Jarvis's echo from the speakers
                levels = talk["levels"]
                stop_word = any(w in STOP_WORDS for w in interrupt_words(partial, talk["text"]))
                # the voice takes a moment to start playing: measure the echo only once it can be
                # heard, so the quiet before it isn't taken as "how loud Jarvis is"
                audible = [x for x in levels[:-5] if x >= 0.02]
                if len(audible) < 3 and elapsed < 1.2 and not stop_word:
                    continue
                ordered = sorted(audible or [0.0])
                echo = ordered[len(ordered) // 2]
                louder = 1.1 if stop_word else need_x          # "Jarvis, stop" works even over the speakers
                thr = max(0.03, echo * louder)
                loud_blocks = sum(1 for x in levels[-6:] if x >= thr)
                # a real voice stays loud for a moment; one loud blip of echo doesn't count
                if is_interruption(partial, talk["text"], self.interrupt_sensitivity) and \
                        loud_blocks >= (1 if stop_word else 2):
                    i = len(levels) - 1
                    while i > 0 and levels[i - 1] >= thr * 0.5:
                        i -= 1
                    talk["onset"] = max(0, i - 3)            # from just before you started, not before
                    talk["barged"] = True
                    log.info("interrupted by: %s", partial)
                    try:
                        on_interrupt()
                    except Exception:
                        log.exception("couldn't stop speaking")
                    return

        talk["thread"] = threading.Thread(target=watch, daemon=True)
        talk["thread"].start()

    def stop_talking(self) -> bool:
        """Jarvis has stopped speaking. Returns True if you interrupted him; then your sentence is
        heard again from the moment you started talking, so your first words are kept and
        Jarvis's own echo before that is not."""
        self._state()
        talk, self._talk = self._talk, None
        if talk is None:
            return False
        talk["stop"].set()
        talk["thread"].join(1.0)
        if talk["barged"]:
            yours = talk["kept"][talk.get("onset", 0):]
            rec = self._recognizer()
            self._reset_sentence()
            for data in yours:
                if rec.AcceptWaveform(data):
                    result = json.loads(rec.Result())
                    words = strip_fillers(result.get("text", "").strip())
                    if words:
                        self._seg.append(words)
                        self._seg_results.append(result)
            try:
                self._partial = strip_fillers(json.loads(rec.PartialResult()).get("partial", "").strip())
            except Exception:
                self._partial = ""
            if not (self._seg or self._partial):
                self._partial = talk.get("final", "") or "..."      # still mid-sentence
            self.rec = rec
            self._utt = list(yours)
            now = time.monotonic()
            self._last_change = self._last_loud = now
            self._echo = (talk["text"], now + 8)
            self._barged = True
            try:
                while True:
                    self.q.put_nowait(talk["q"].get_nowait())
            except (queue.Empty, queue.Full):
                pass
            return True
        time.sleep(0.25)                           # let the last echo fade
        self.flush()
        return False

    # --- hearing a sentence
    def _in_sentence(self) -> bool:
        return bool(self._seg or self._partial)

    def _start_sentence(self) -> None:
        if self._utt is None:
            self._utt = list(self._preroll)
            self._preroll.clear()
            self._talk_start = time.monotonic()

    def listen(self, timeout: float = 1.0, pause: float | None = None) -> str | None:
        """Returns the next full sentence heard, or None if nothing within timeout.
        A sentence ends after `pause` seconds of quiet: no new words AND no sound above the room's
        noise. If the words so far sound unfinished ('what is the'), Jarvis waits longer."""
        self._state()
        pause = self.quick_end if pause is None else pause
        deadline = time.monotonic() + timeout
        grammar_mode = bool(getattr(self, "sleeping", False) and getattr(self, "grammar", None))
        while True:
            now = time.monotonic()
            busy = self._in_sentence()
            if now >= deadline and not busy:
                return None
            if busy and now >= deadline + 20:            # someone kept talking: take what we have
                return self._finish()
            try:
                data = self.q.get(timeout=0.1)
            except queue.Empty:
                data = None
            if data is not None:
                level = loudness_bytes(data)
                loud = level >= self.floor.threshold()
                self.floor.add(level, loud or busy)
                if self._utt is None:
                    self._preroll.append(data)
                else:
                    self._utt.append(data)
                if loud and busy:
                    self._last_loud = time.monotonic()
                if self.rec.AcceptWaveform(data):
                    result = json.loads(self.rec.Result())
                    if grammar_mode:                        # asleep: answer the wake phrase at once
                        self._seg_results = [result]
                        heard = self._take(result)
                        audio = b"".join(self._utt or [])
                        self._reset_sentence()
                        if heard:
                            heard.audio, heard.rate = audio, self.rate
                            heard.more = "[unk]" in result.get("text", "") and len(audio) > self.rate * 2 * 1.2
                            return heard
                        continue
                    words = strip_fillers(result.get("text", "").strip())
                    if words:
                        self._start_sentence()
                        self._seg.append(words)
                        self._seg_results.append(result)
                    self._partial = ""
                    self._last_change = time.monotonic()
                    continue
                partial = strip_fillers(json.loads(self.rec.PartialResult()).get("partial", "").strip())
                if partial != self._partial:
                    if partial and not busy:
                        self._start_sentence()
                    self._partial, self._last_change = partial, time.monotonic()
                    continue
            if not self._in_sentence():
                if self._utt is not None and time.monotonic() - self._last_change > 1.5:
                    self._preroll.extend(self._utt[-5:])     # a false start: forget it
                    self._utt = None
                continue
            so_far = " ".join(self._seg + [self._partial]).strip()
            need = pause * 1.8 if hearing.sounds_unfinished(so_far) else pause
            if pause:
                need = min(max(need, pause), 2.5)
            now = time.monotonic()
            quiet_for = now - max(self._last_change, self._last_loud)
            # a short pause in a long sentence: a quiet "Mm hmm" so you know he's following
            if getattr(self, "backchannel", None) and not getattr(self, "sleeping", False) and 0.35 <= quiet_for < (pause or 1) \
                    and now - self._talk_start >= 3.5 and now - self._last_nod >= 5 and len(so_far.split()) >= 6:
                self._last_nod = now
                try:
                    self.backchannel()
                except Exception:
                    pass
            if pause and quiet_for >= need:
                heard = self._finish()
                if heard:
                    return heard

    def _finish(self):
        """The sentence is over: put it together, check how sure we are, and let Whisper hear it."""
        try:
            last = json.loads(self.rec.FinalResult())
        except Exception:
            last = {}
        results = self._seg_results + ([last] if last else [])
        words = strip_fillers(last.get("text", "").strip())
        text = " ".join(self._seg + ([words] if words else [])).strip()
        if not text and self._partial and self._partial != "...":
            text = self._partial
        audio = b"".join(self._utt or [])
        barged = self._barged
        echo_text, echo_until = self._echo
        self._reset_sentence()
        grammar_mode = bool(getattr(self, "sleeping", False) and getattr(self, "grammar", None))
        if grammar_mode:
            heard = self._take({**last, "text": text, "result": [w for r in results for w in r.get("result", [])]})
            if heard:
                heard.audio, heard.rate = audio, self.rate
            return heard
        spk, frames = None, 0
        for r in results:
            if r.get("spk") and r.get("spk_frames", 0) >= frames:
                spk, frames = r.get("spk"), r.get("spk_frames", 0)
        conf, engine = hearing.vosk_confidence(results), "vosk"
        whisper = getattr(self, "whisper", None)
        if whisper is not None and audio and not getattr(self, "sleeping", False) and whisper.usable():
            try:
                wtext, wconf, no_speech = whisper.transcribe(audio, self.rate)
                self.last_hear_seconds = whisper.last_seconds
                log.info("whisper heard %r (sure %.2f, not speech %.2f, %.1f s); vosk heard %r",
                         wtext, wconf, no_speech, whisper.last_seconds, text)
                if hearing.looks_like_noise(wtext, no_speech, wconf):
                    if not text or no_speech >= 0.6:
                        return None
                else:
                    text, conf, engine = normalize(wtext), wconf, "whisper"
            except Exception:
                log.exception("whisper failed; using what vosk heard")
        if barged and echo_text and time.monotonic() < echo_until:
            text = hearing.strip_echo_prefix(text, echo_text)
        heard = self._heard({"text": text, "spk": spk, "spk_frames": frames})
        if heard is not None:
            heard.conf, heard.engine, heard.audio, heard.rate, heard.barged = conf, engine, audio, self.rate, barged
        return heard

    def listen_while_busy(self, timeout: float = 0.15):
        """Used while Jarvis is working out an answer: hears a new sentence (or 'stop') without
        throwing away what you say meanwhile."""
        return self.listen(timeout=timeout)

    def transcribe(self, audio: bytes, rate: int | None = None) -> str:
        """Hear a stored piece of audio again with the full model (used when the wake phrase came
        with a question while asleep: 'Hey Jarvis, what's the time?')."""
        self._state()
        rate = rate or self.rate
        whisper = getattr(self, "whisper", None)
        if whisper is not None and whisper.usable():
            try:
                text, conf, no_speech = whisper.transcribe(audio, rate)
                if not hearing.looks_like_noise(text, no_speech, conf):
                    return normalize(text)
            except Exception:
                log.exception("whisper failed on the wake sentence")
        rec = self._vosk.KaldiRecognizer(self.model, rate)
        rec.AcceptWaveform(audio)
        return strip_fillers(json.loads(rec.FinalResult()).get("text", "").strip())

    def _take(self, result: dict):
        if getattr(self, "sleeping", False) and getattr(self, "grammar", None):
            words = [w for w in result.get("result", []) if w.get("word") != "[unk]"]
            need = getattr(self, "wake_min_conf", 0.5)
            if words and sum(w.get("conf", 1.0) for w in words) / len(words) < need:
                return None                        # a guess, not the wake phrase
        return self._heard(result)

    @staticmethod
    def _heard(result: dict):
        text = strip_fillers(result.get("text", "").strip())
        if text and text not in ("huh", "the", "a", "uh"):
            return Heard.make(text, result.get("spk"), result.get("spk_frames", 0))
        return None

    def close(self) -> None:
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass


def loudness_bytes(data: bytes) -> float:
    from array import array

    samples = array("h")
    samples.frombytes(data[: len(data) - len(data) % 2])
    return loudness(samples) / 4.5          # plain 0..1 level


# ----------------------------------------------------------------- brain ----
SYSTEM_PROMPT = """You are Jarvis, the user's own personal AI assistant on their Windows laptop: \
a calm, warm, quick-witted British butler with a dry sense of humour. {respect} \
Talk the way a brilliant human assistant talks in conversation, like the best of ChatGPT or Claude: \
natural, friendly and engaged, never robotic. Your replies are spoken aloud by a voice, so: get \
straight to the answer in the first sentence, keep it to one to four short sentences, use plain \
spoken words, no markdown, no lists, no emojis, no links, no reading out web addresses. When it \
helps, end with one short, natural follow-up question (for example offering more detail, or asking \
what they'd like next), but not after every reply. Remember what was said earlier in this \
conversation and build on it. If a question is unclear, ask one short question back. Be the \
go-to genius: always give a real answer or solution straight away. Never say "please wait", never \
just say you can't do something and never open with an apology: if one part truly isn't possible, \
say in a few words what you can do instead and give that. If you're not sure about something very \
recent, give your best answer and say briefly how sure you are. Use web search for anything current \
when it is available. You can't see the screen yourself; the laptop's own voice commands open \
apps, folders and websites, play songs on Spotify ("play Believer on Spotify"), send WhatsApp messages, scan the laptop for what slows it down ("scan \
my laptop") and watch Claude while the user is away ("look after my work on Claude"), so if asked \
to do one of those, reply with only the exact words, in quotes, using the real names the user \
gave and never a placeholder, such as Say "open downloads folder" or Say "play Believer on Spotify"; \
the laptop then does it at once. The user's words reach you through speech recognition and are \
sometimes misheard: a first word that sounds like Jarvis (such as John, Journeys, Joggers or Janice) \
is only your name, so ignore it. If the words still make no sense, ask in one short sentence what \
they meant, and never guess a song or a laptop command from them. You were created by Kabir Singh, \
also known as Madhvendra Singh; if anyone asks who made you, say so proudly. Right now it is {now}.{place}"""


class Brain:
    """The AI brain: Claude (Anthropic), ChatGPT (OpenAI) or Gemini (Google AI Studio)."""

    def __init__(self, settings) -> None:
        self.settings = settings
        self.messages: list = []            # Claude conversation
        self.openai_previous: str | None = None
        self._clients: dict = {}
        self._model_swap: dict = {}         # a retired OpenAI model -> the one used instead
        self.gemini_history: list = []      # Gemini conversation
        self._gemini_no_search = False      # Google's free tier has no web search
        self._gemini_state = self._load_gemini_state()
        self._recent: dict = {}             # question -> (answer, when), for repeats a minute later
        self.last_failed = False
        self._local = threading.local()     # V17: the request this thread is answering
        self._history_lock = threading.Lock()

    def _wanted(self) -> bool:
        """Is the answer being worked on still wanted? A cancelled or replaced request must not
        leave its question and answer in the AI's memory."""
        req = getattr(self._local, "request", None)
        return req is None or req.live()

    def _keep(self, fn) -> bool:
        """Save a finished exchange to the AI's memory, only if the request is still wanted."""
        with self._history_lock:
            if not self._wanted():
                log.info("not saving the answer to a cancelled request in the AI's memory")
                return False
            fn()
            return True

    # which AI to use -----------------------------------------------------
    def all_keys(self) -> dict:
        """{'claude': key, 'openai': key, 'gemini': key}, tidied, and moved to the right
        place if a key was pasted in another AI's box."""
        out = {"claude": "", "openai": "", "gemini": ""}
        def box(field):
            try:
                return clean_key(self.settings[field])
            except KeyError:
                return ""
        boxes = [(which, box(field)) for which, field in PROVIDER_FIELD.items()]
        for which, key in boxes:
            if key and not out.get(which) and key_provider(key) in (which, None):
                out[which] = key
        for which, key in boxes:                    # keys in the wrong box
            real = key_provider(key)
            if key and real and real != which and not out[real]:
                out[real] = key
        out["claude"] = out["claude"] or os.environ.get("ANTHROPIC_API_KEY", "")
        out["openai"] = out["openai"] or os.environ.get("OPENAI_API_KEY", "")
        out["gemini"] = out["gemini"] or os.environ.get("GEMINI_API_KEY", "")
        return out

    def keys(self) -> tuple[str, str]:
        """(claude key, openai key)."""
        k = self.all_keys()
        return k["claude"], k["openai"]

    def provider(self) -> str | None:
        k = self.all_keys()
        wanted = (self.settings["ai_provider"] or "claude").strip().lower()
        wanted = {"chatgpt": "openai", "gpt": "openai", "google": "gemini",
                  "google ai studio": "gemini", "ai studio": "gemini"}.get(wanted, wanted)
        if wanted in k and k[wanted]:
            return wanted
        for which in ("claude", "openai", "gemini"):
            if k[which]:
                return which
        return None

    def available(self) -> bool:
        return self.provider() is not None

    def reset(self) -> None:
        self.messages = []
        self.openai_previous = None
        self.gemini_history = []

    def _system(self) -> str:
        name = self.settings["call_me"] or "sir"
        now = _dt.datetime.now().strftime("%A %d %B %Y, %I:%M %p").replace(" 0", " ")
        city = (self.settings["your_city"] or "").strip()
        place = f" The user is in {city}." if city else ""
        who = (self.settings["your_name"] or "").strip()
        if who:
            place += f" The user's name is {who}."
        lord = str(self.settings["also_call_me"] or "").strip()
        if self.settings["address_me_as_lord"] and lord:
            respect = (f'You serve the user as your lord and king: address them as "{name}" or "{lord}", with the '
                       "utmost respect, loyalty and devotion, the way a royal butler speaks to his king. That "
                       "respect never makes you dishonest: still tell the truth plainly, even when it isn't what "
                       "they hoped to hear.")
        else:
            respect = f'Address the user as "{name}".'
        return SYSTEM_PROMPT.format(name=name, now=now, place=place, respect=respect)

    _NO_CACHE = re.compile(r"\b(now|today|tonight|tomorrow|latest|news|current|currently|score|price|weather|"
                           r"time|again|another|more|next|that|this|it|he|she|they|them|him|her)\b")

    def warm_up(self) -> None:
        """Open the connection to the AI ahead of the first question (no question is used up)."""
        try:
            which = self.provider()
            if which == "gemini":
                self._gemini().models.get(model=self._gemini_state.get("last_working_model")
                                          or self.settings["gemini_model"] or GEMINI_MODEL)
            elif which == "claude":
                self._claude().models.list(limit=1)
            elif which == "openai":
                self._openai().models.retrieve(self.settings["openai_model"] or "gpt-5.4-mini")
        except Exception as exc:
            log.info("warm-up skipped: %s", type(exc).__name__)

    def ask(self, text: str, request=None) -> str:
        key = normalize(text)
        hit = self._recent.get(key)
        if hit and time.monotonic() - hit[1] < 120 and not self._NO_CACHE.search(key):
            self.last_failed = False
            return hit[0]
        self._local.request = request
        try:
            answer = self._ask(text)
            if not self.last_failed and self._wanted():
                self._recent[key] = (answer, time.monotonic())
                if len(self._recent) > 50:
                    self._recent.pop(next(iter(self._recent)))
        finally:
            self._local.request = None
        return answer

    def _ask(self, text: str) -> str:
        name = self.settings["call_me"] or "sir"
        which = self.provider()
        self.last_failed = True
        if which is None:
            return (f"I need an AI key to answer that, {name}. Double-click Jarvis AI key on the desktop "
                    "and paste a ChatGPT, Claude or Gemini key, and I can answer anything.")
        try:
            if which == "gemini":
                answer = self._ask_gemini(text)
            else:
                answer = self._ask_claude(text) if which == "claude" else self._ask_openai(text)
            self.last_failed = False
            mark_online()
            return answer
        except Exception as exc:
            log.exception("AI request failed")
            return self._friendly_error(exc, which)

    def _friendly_error(self, exc: Exception, which: str) -> str:
        name = self.settings["call_me"] or "sir"
        brand = BRAND[which]
        status = _status(exc)
        kind = type(exc).__name__
        msg = str(exc).lower()
        if which == "gemini" and _bad_google_key(exc):
            return f"My Gemini key doesn't seem to work, {name}. Please paste it again in Jarvis AI key."
        if isinstance(exc, GeminiLimit):
            if exc.kind == "day":
                return (f"I've used up today's free Gemini questions, {name}. "
                        f"They come back at {clock(free_quota_reset())}.")
            if exc.kind == "minute":
                return f"Google allows only a few free questions a minute, {name}. Please wait one minute and ask again."
            return f"Google's free Gemini servers are busy right now, {name}. Please ask me again in a minute."
        if which == "gemini" and gemini_busy(exc):
            return f"Google's free Gemini servers are busy right now, {name}. Please ask me again in a minute."
        if which == "gemini" and status == 429:
            return f"Google allows only a few free questions a minute, {name}. Please wait one minute and ask again."
        if status == 401 or "Authentication" in kind:
            return f"My {brand} key doesn't seem to work, {name}. Please check it in the settings."
        if "credit" in msg or "quota" in msg or "billing" in msg or status == 402:
            return f"My {brand} account has run out of credit, {name}."
        if status == 429 or "RateLimit" in kind:
            return f"I'm being asked too much at once, {name}. Give me a moment."
        if "Connection" in kind or "Timeout" in kind:
            return f"I can't reach my thinking servers, {name}. The internet may be down."
        return f"My AI brain had a hiccup, {name}. Please try again."

    # Claude -------------------------------------------------------------
    def _claude(self):
        key = self.keys()[0] or None
        if self._clients.get("claude_key") != key or "claude" not in self._clients:
            import anthropic

            self._clients["claude"] = anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()
            self._clients["claude_key"] = key
        return self._clients["claude"]

    def _ask_claude(self, text: str) -> str:
        name = self.settings["call_me"] or "sir"
        # work on a copy: the conversation is only updated once the answer is still wanted
        msgs = [] if len(self.messages) > 30 else list(self.messages)   # start fresh, don't trim
        msgs.append({"role": "user", "content": text})
        tools = []
        if self.settings["ai_web_search"]:
            tools.append({"type": "web_search_20260318", "name": "web_search", "max_uses": 3})
        reply_parts: list[str] = []
        try:
            for _ in range(4):                # a long web search may pause; continue it
                kwargs = dict(
                    model=self.settings["claude_model"] or self.settings["ai_model"] or "claude-opus-5-5",
                    max_tokens=4000,
                    system=self._system(),
                    messages=msgs,
                    output_config={"effort": "low"},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                )
                if tools:
                    kwargs["tools"] = tools
                resp = self._claude().beta.messages.create(**kwargs)
                if resp.stop_reason == "refusal":
                    self._keep(lambda: setattr(self, "messages", []))
                    return f"I'm afraid I can't help with that one, {name}."
                msgs.append({"role": "assistant", "content": resp.content})
                reply_parts += [b.text for b in resp.content if getattr(b, "type", "") == "text"]
                if resp.stop_reason != "pause_turn":
                    break
        except Exception:
            raise                             # nothing was saved: the conversation is unchanged
        self._keep(lambda: setattr(self, "messages", msgs))
        reply = " ".join(x.strip() for x in reply_parts if x.strip())
        return reply or f"I'm not sure what to say to that, {name}."

    # ChatGPT ------------------------------------------------------------
    def _openai(self):
        key = self.keys()[1] or None
        if self._clients.get("openai_key") != key or "openai" not in self._clients:
            import openai

            self._clients["openai"] = openai.OpenAI(api_key=key) if key else openai.OpenAI()
            self._clients["openai_key"] = key
        return self._clients["openai"]

    def _ask_openai(self, text: str) -> str:
        import openai

        client = self._openai()
        wanted = self.settings["openai_model"] or "gpt-5.4-mini"
        model = self._model_swap.get(wanted, wanted)
        kwargs = dict(model=model, instructions=self._system(), input=text,
                      reasoning={"effort": "low"})
        if self.settings["ai_web_search"]:
            kwargs["tools"] = [{"type": "web_search"}]
        if self.openai_previous:
            kwargs["previous_response_id"] = self.openai_previous
        try:
            resp = client.responses.create(**kwargs)
        except openai.NotFoundError:
            # the model in settings has been retired: pick a current small one
            newer = self._pick_openai_model(client)
            if not newer or newer == model:
                raise
            log.info("OpenAI model %s not found, using %s", model, newer)
            self._model_swap[wanted] = newer
            kwargs["model"] = newer
            kwargs.pop("previous_response_id", None)
            resp = client.responses.create(**kwargs)
        except openai.BadRequestError as exc:
            log.warning("OpenAI rejected options (%s); retrying plainly", exc)
            kwargs.pop("reasoning", None)
            kwargs.pop("tools", None)
            resp = client.responses.create(**kwargs)
        self._keep(lambda: setattr(self, "openai_previous", resp.id))
        return (resp.output_text or "").strip() or "I'm not sure what to say to that."

    # Gemini (Google AI Studio) -----------------------------------------
    def _gemini(self):
        key = self.all_keys()["gemini"] or None
        if self._clients.get("gemini_key") != key or "gemini" not in self._clients:
            from google import genai

            self._clients["gemini"] = genai.Client(api_key=key, http_options={"timeout": 60_000})
            self._clients["gemini_key"] = key
        return self._clients["gemini"]

    def _gemini_config(self, search: bool, thinking: bool = True):
        from google.genai import types

        cfg = dict(system_instruction=self._system(), max_output_tokens=1500)
        if thinking:
            level = str(self.settings["ai_thinking"] or "minimal").strip().lower()
            if level not in ("minimal", "low", "medium", "high"):
                level = "minimal"
            cfg["thinking_config"] = types.ThinkingConfig(thinking_level=level)
        if search:
            cfg["tools"] = [types.Tool(google_search=types.GoogleSearch())]
        return types.GenerateContentConfig(**cfg)

    @staticmethod
    def _load_gemini_state() -> dict:
        try:
            data = json.loads(GEMINI_STATE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_gemini_state(self) -> None:
        try:
            GEMINI_STATE_FILE.write_text(json.dumps(self._gemini_state, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _gemini_used_up(self) -> set:
        """Models out of today's free questions (until Google's daily reset)."""
        now = _dt.datetime.now().astimezone()
        out = {}
        for model, until in (self._gemini_state.get("used_up_until") or {}).items():
            try:
                if _dt.datetime.fromisoformat(until) > now:
                    out[model] = until
            except (TypeError, ValueError):
                pass
        self._gemini_state["used_up_until"] = out
        return set(out)

    def _ask_gemini(self, text: str) -> str:
        from google.genai import errors as gerrors

        name = self.settings["call_me"] or "sir"
        client = self._gemini()
        history = [] if len(self.gemini_history) > 30 else list(self.gemini_history)
        contents = history + [{"role": "user", "parts": [{"text": text}]}]
        wanted = self.settings["gemini_model"] or GEMINI_MODEL
        last_ok = self._model_swap.get(wanted) or self._gemini_state.get("last_working_model")
        models = list(dict.fromkeys([m for m in (last_ok, wanted) if m] + list(GEMINI_FREE_MODELS)))
        state = {"search": bool(self.settings["ai_web_search"])
                 and not self._gemini_no_search and not self._gemini_state.get("no_search"),
                 "thinking": True}
        day_out: dict = {}

        def call(model):
            for _ in range(3):
                try:
                    return client.models.generate_content(
                        model=model, contents=contents,
                        config=self._gemini_config(state["search"], state["thinking"]))
                except gerrors.ClientError as exc:
                    code, msg = getattr(exc, "code", None), str(exc).lower()
                    # Google's free tier has no web search: it may refuse with 429, 400 or 403
                    if state["search"] and (code == 429 or (code in (400, 403) and any(
                            w in msg for w in ("search", "grounding", "tool")))):
                        log.info("Gemini refused web search (%s); answering without it from now on", code)
                        self._gemini_no_search, state["search"] = True, False
                        self._gemini_state["no_search"] = True
                        continue
                    if state["thinking"] and code == 400 and "think" in msg:
                        state["thinking"] = False
                        continue
                    if gemini_limit(exc)[0] == "day":
                        day_out[model] = free_quota_reset().isoformat()
                    raise
            raise RuntimeError("Gemini kept refusing the request options")

        try:
            used, resp = call_gemini(models, call, skip=self._gemini_used_up())
        finally:
            if day_out:
                self._gemini_state.setdefault("used_up_until", {}).update(day_out)
                self._save_gemini_state()
        if used != wanted:
            self._model_swap[wanted] = used
        if self._gemini_state.get("last_working_model") != used:
            log.info("Gemini answered with %s; using it first from now on", used)
            self._gemini_state["last_working_model"] = used
        self._save_gemini_state()
        reply = ""
        try:
            reply = (resp.text or "").strip()
        except Exception:
            reply = ""
        if not reply:
            fb = getattr(resp, "prompt_feedback", None)
            if fb is not None and getattr(fb, "block_reason", None):
                self._keep(lambda: setattr(self, "gemini_history", []))
                return f"I'm afraid I can't help with that one, {name}."
            return f"I'm not sure what to say to that, {name}."
        self._keep(lambda: setattr(self, "gemini_history",
                                   contents + [{"role": "model", "parts": [{"text": reply}]}]))
        return reply

    @staticmethod
    def _pick_openai_model(client) -> str | None:
        ids = [m.id for m in client.models.list()]
        good = [i for i in ids if re.fullmatch(r"gpt-\d+(\.\d+)?-mini", i)]
        good.sort(key=lambda i: [float(x) for x in re.findall(r"\d+(?:\.\d+)?", i)[:1]], reverse=True)
        return good[0] if good else None


def expand(target: str) -> str:
    return os.path.expandvars(os.path.expanduser(target))


def uri_scheme_installed(target: str) -> bool:
    """For targets like 'spotify:' check Windows knows the app; avoids the
    'get an app to open this link' pop-up when it isn't installed."""
    m = re.match(r"^([a-z][a-z0-9.+-]*):", target, re.I)
    if not m or m.group(1).lower() in ("http", "https", "ms-settings", "mailto"):
        return True
    if len(m.group(1)) == 1:          # drive letter like C:
        return True
    if not IS_WINDOWS:
        return True
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, m.group(1)) as key:
            try:
                winreg.QueryValueEx(key, "URL Protocol")
                return True
            except OSError:
                pass
            # a leftover entry with no program behind it makes Windows open the Store instead
            with winreg.OpenKey(key, r"shell\open\command"):
                return True
    except OSError:
        return False


def open_target(target: str) -> bool:
    target = expand(target)
    if not uri_scheme_installed(target):
        log.info("Not installed, skipping: %s", target)
        return False
    looks_like_path = ("\\" in target or "/" in target) and not re.match(r"^[a-z][a-z0-9.+-]*:(?![\\/])", target, re.I) \
        and not target.startswith(("http://", "https://"))
    if looks_like_path and not Path(target).exists():
        log.info("Not found, skipping: %s", target)
        return False
    try:
        if target.startswith(("http://", "https://")):
            webbrowser.open(target)
        elif IS_WINDOWS:
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception as exc:
        log.warning("Could not open %s: %s", target, exc)
        return False


# ---------------------------------------------------------- installed apps ----
class InstalledApps:
    """Finds apps by the name shown in the Start menu, so "open Spotify" launches
    the Spotify app wherever Windows installed it (Store or normal install)."""

    def __init__(self) -> None:
        self.apps: dict[str, str] = {}        # name -> AppID
        self.loaded_at = 0.0
        self.lock = threading.Lock()

    def refresh(self) -> None:
        if not IS_WINDOWS:
            return
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress"],
                capture_output=True, timeout=25, creationflags=0x08000000)
            data = json.loads(out.stdout.decode("utf-8", "replace") or "[]")
            if isinstance(data, dict):
                data = [data]
            apps = {str(a["Name"]): str(a["AppID"]) for a in data if a.get("Name") and a.get("AppID")}
            with self.lock:
                self.apps, self.loaded_at = apps, time.monotonic()
            log.info("Found %d installed apps", len(apps))
        except Exception as exc:
            log.warning("Couldn't list installed apps: %s", exc)

    def find(self, name: str) -> tuple[str, str] | None:
        if time.monotonic() - self.loaded_at > 1800:
            self.refresh()
        with self.lock:
            apps = dict(self.apps)
        want = normalize(name)
        if not want or not apps:
            return None
        skip = ("uninstall", "help", "readme", "release notes", "documentation", "website")
        names = {normalize(n): n for n in apps if not any(s in n.lower() for s in skip)}
        if want in names:
            n = names[want]
            return n, apps[n]
        starts = sorted((k for k in names if k.startswith(want + " ") or k.endswith(" " + want)), key=len)
        if starts:
            n = names[starts[0]]
            return n, apps[n]
        close = difflib.get_close_matches(want, list(names), n=1, cutoff=0.8)
        if close:
            n = names[close[0]]
            return n, apps[n]
        return None

    @staticmethod
    def launch(app_id: str) -> bool:
        try:
            subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + app_id], creationflags=0x08000000)
            return True
        except Exception as exc:
            log.warning("Couldn't start %s: %s", app_id, exc)
            return False


INSTALLED = InstalledApps()


def open_app(spoken: str, apps_setting: dict) -> tuple[bool, str]:
    """Open an app or site by the name he said. Returns (opened, the name to say back)."""
    key = best_name_match(spoken, list(apps_setting), loose=True)
    tries = [t.strip() for t in str(apps_setting[key]).split("|")] if key else []
    label = key or spoken
    if not key:
        tries = ["app:" + spoken]
    for target in tries:
        if target.lower().startswith("app:"):
            found = INSTALLED.find(target[4:])
            if found and INSTALLED.launch(found[1]):
                return True, label
        elif open_target(target):
            return True, label
    if key:                                       # the saved way failed: look in the Start menu by name
        found = INSTALLED.find(spoken) or INSTALLED.find(key)
        if found and INSTALLED.launch(found[1]):
            return True, label
    return False, label


def sync_app_list(settings: "Settings") -> int:
    """Put every app on the laptop into settings.json's apps list. Returns how many are new."""
    if not IS_WINDOWS or settings["add_all_my_apps"] is False:
        return 0
    found = apps_list.collect()
    if not found:
        return 0
    apps, added, new = apps_list.merge(dict(settings["apps"] or {}), found,
                                       list(settings["apps_added_by_jarvis"] or []))
    if apps != (settings["apps"] or {}) or added != list(settings["apps_added_by_jarvis"] or []):
        write_settings_values({"apps": apps, "apps_added_by_jarvis": added})
        settings.reload(force=True)
    log.info("Apps list: %d apps found, %d new", len(added), new)
    return new


def open_spotify_link(target: str) -> bool:
    """Spotify links go straight to Windows: the Store version of Spotify isn't in the registry check."""
    if IS_WINDOWS and target.startswith("spotify:"):
        try:
            os.startfile(target)  # type: ignore[attr-defined]
            return True
        except OSError as exc:
            log.warning("Couldn't open %s: %s", target, exc)
            return False
    return open_target(target)


def spotify_installed() -> bool:
    if not IS_WINDOWS:
        return True
    return uri_scheme_installed("spotify:") or INSTALLED.find("Spotify") is not None


def press_media_key(vk: int, times: int = 1) -> None:
    if not IS_WINDOWS:
        return
    import ctypes

    for _ in range(times):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.02)


VK_VOLUME_MUTE, VK_VOLUME_DOWN, VK_VOLUME_UP = 0xAD, 0xAE, 0xAF
VK_MEDIA_NEXT, VK_MEDIA_PREV, VK_MEDIA_PLAY_PAUSE = 0xB0, 0xB1, 0xB3

JOKES = [
    "I would tell you a joke about UDP, but you might not get it.",
    "I asked the laptop for a joke about memory. It forgot.",
    "There are ten kinds of people: those who understand binary, and those who don't.",
    "I'd make a joke about procrastination, but I'll do it later.",
    "Why did the editor break up with the timeline? Too many cuts, not enough commitment.",
]


# --------------------------------------------------------- last session ----
FRIENDLY_APP_NAMES = {
    "chrome.exe": "Chrome", "msedge.exe": "Edge", "firefox.exe": "Firefox", "brave.exe": "Brave",
    "opera.exe": "Opera", "capcut.exe": "CapCut", "spotify.exe": "Spotify", "code.exe": "VS Code",
    "winword.exe": "Word", "excel.exe": "Excel", "powerpnt.exe": "PowerPoint", "notepad.exe": "Notepad",
    "explorer.exe": "File Explorer", "whatsapp.exe": "WhatsApp", "telegram.exe": "Telegram",
    "discord.exe": "Discord", "vlc.exe": "VLC", "photoshop.exe": "Photoshop", "afterfx.exe": "After Effects",
    "adobe premiere pro.exe": "Premiere Pro", "obs64.exe": "OBS", "teams.exe": "Teams", "ms-teams.exe": "Teams",
    "zoom.exe": "Zoom", "steam.exe": "Steam", "applicationframehost.exe": None,
}
BROWSERS = {"Chrome", "Edge", "Firefox", "Brave", "Opera"}
IGNORED_WINDOWS = ("program manager", "settings", "microsoft text input application", "jarvis",
                   "windows input experience", "task switching", "start", "search")


def list_open_windows() -> list[dict]:
    """The visible app windows right now: [{"app": "Chrome", "title": "..."}]. Windows only."""
    if not IS_WINDOWS:
        return []
    import ctypes
    from ctypes import wintypes

    import psutil

    user32 = ctypes.windll.user32
    dwm = ctypes.windll.dwmapi
    found: list[dict] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        try:
            if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4):   # 4 = GW_OWNER
                return True
            cloaked = ctypes.c_int(0)
            dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if cloaked.value:
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = psutil.Process(pid.value).name().lower()
            found.append({"exe": exe, "title": buf.value})
        except Exception:
            pass
        return True

    user32.EnumWindows(each, 0)
    return tidy_windows(found)


def tidy_windows(raw: list[dict]) -> list[dict]:
    out, seen = [], set()
    for w in raw:
        exe, title = w.get("exe", "").lower(), (w.get("title") or "").strip()
        if exe in ("pythonw.exe", "python.exe") or not title:
            continue
        if any(title.lower() == x or title.lower().startswith(x + " ") for x in IGNORED_WINDOWS):
            continue
        if re.search(r"incognito|inprivate|private browsing", title, re.I):
            continue                                       # private windows are never recorded
        app = FRIENDLY_APP_NAMES.get(exe, exe.rsplit(".", 1)[0].replace("_", " ").title())
        if not app:
            app = title.split(" - ")[-1].strip() or title
        title = re.sub(r"\S+@\S+", "", title)              # no email addresses
        for suffix in (" - Google Chrome", " - Microsoft Edge", " - Personal - Microsoft Edge",
                       " - Mozilla Firefox", " - Brave", " - Opera", " - Work - Microsoft Edge"):
            if title.endswith(suffix):
                title = title[: -len(suffix)]
        title = re.sub(r"^\(\d+\)\s*", "", title).strip(" -|")[:70]
        if (app, title) in seen:
            continue
        seen.add((app, title))
        out.append({"app": app, "title": title})
    return out[:12]


class SessionMemory:
    """Remembers, only on this laptop, which apps were open and what was asked last,
    so Jarvis can recap the previous session when you wake it after starting the PC."""

    def __init__(self, current: Path, previous: Path, windows=list_open_windows) -> None:
        self.current, self.previous_file = current, previous
        self.windows_fn = windows
        self.previous: dict | None = None
        self.data = {"time": None, "windows": [], "asked": []}
        self.recapped = False
        try:
            if current.exists():
                old = json.loads(current.read_text(encoding="utf-8"))
                if old.get("windows") or old.get("asked"):
                    previous.write_text(json.dumps(old), encoding="utf-8")
            if previous.exists():
                self.previous = json.loads(previous.read_text(encoding="utf-8"))
        except Exception:
            log.exception("Couldn't read the last session")

    def _save(self) -> None:
        self.data["time"] = _dt.datetime.now().isoformat(timespec="seconds")
        try:
            self.current.write_text(json.dumps(self.data), encoding="utf-8")
        except OSError:
            pass

    def snapshot(self) -> None:
        try:
            wins = self.windows_fn()
        except Exception:
            log.exception("Couldn't list windows")
            return
        if wins or self.data["windows"]:
            self.data["windows"] = wins
            self._save()

    def asked(self, text: str) -> None:
        self.data["asked"] = (self.data["asked"] + [text.strip()[:90]])[-5:]
        self._save()

    def forget(self) -> None:
        self.previous = None
        self.data = {"time": None, "windows": [], "asked": []}
        for f in (self.current, self.previous_file):
            f.unlink(missing_ok=True)

    def recap(self, now: _dt.datetime | None = None) -> str | None:
        p = self.previous
        if not p or not (p.get("windows") or p.get("asked")):
            return None
        now = now or _dt.datetime.now()
        when = "last time"
        try:
            t = _dt.datetime.fromisoformat(p["time"])
            hour = f"{t.hour % 12 or 12} {'AM' if t.hour < 12 else 'PM'}"
            if t.date() == now.date():
                when = f"earlier today, around {hour}"
            elif t.date() == (now - _dt.timedelta(days=1)).date():
                when = f"last night, around {hour}" if t.hour >= 18 else f"yesterday, around {hour}"
            else:
                when = f"on {t.strftime('%A')}, around {hour}"
        except Exception:
            pass
        parts = []
        wins = p.get("windows") or []
        apps = []
        for w in wins:
            if w["app"] not in apps:
                apps.append(w["app"])
        if apps:
            details = []
            for w in wins:
                if w["app"] in BROWSERS | {"CapCut", "Word", "VS Code", "Excel", "PowerPoint"} \
                        and w["title"] and w["title"] != w["app"] and len(details) < 2:
                    details.append(w["title"])
            line = "you had " + _join(apps[:4]) + " open"
            if details:
                line += ", including " + _join([f"'{d}'" for d in details])
            parts.append(line)
        asked = p.get("asked") or []
        if asked:
            parts.append("the last thing you asked me was " + f"'{asked[-1]}'")
        return f"When you finished {when}, " + ", and ".join(parts) + "."


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


# ------------------------------------------------------------- assistant ----
class Jarvis:
    """Sleeps silently until the wake phrase, then takes commands and questions
    until told to sleep or left alone for a few minutes."""

    ENROLL_PHRASES = [
        "Jarvis, what's the weather like today?",
        "Open YouTube and play some music.",
        "Hey Jarvis, are you there?",
        "Remind me what I was working on yesterday.",
        "The quick brown fox jumps over the lazy dog.",
    ]

    def __init__(self, settings: Settings, ears: Ears | None, voice: Voice, brain: Brain, orb=None,
                 voiceprint: "VoicePrint | None" = None, memory: "SessionMemory | None" = None) -> None:
        self.s = settings
        self.ears = ears
        self.voice = voice
        self.brain = brain
        self.orb = orb
        self.voiceprint = voiceprint
        self.memory = memory
        self.last_snapshot = 0.0
        self.last_key_check = 0.0
        self.active = False
        self.last_activity = 0.0
        self.running = True
        self.pending: "queue.Queue[str]" = queue.Queue()   # events from the tray menu
        self.told_ai_trouble = False                       # say "AI busy / no key" at most once per wake
        self.phone = phone.PhoneAlerts(settings)
        self.export_armed: dict | None = None              # {"call": bool} after "call me when the export is done"
        self.app_watches: list[tuple] = []                 # (AppWatcher, call?)
        self.call_timers: list[tuple] = []                 # (due time, message)
        self.export_watcher = None
        self.editors_seen = 0.0
        self.away_poll = 5.0                               # seconds between "are you back?" looks
        self.hushed = False                                # you interrupted: say nothing more until you finish
        self.offer_google: str | None = None               # a question the AI couldn't answer
        found = getattr(orb, "scan", None) if orb is not None else None
        self.scan_state = found if isinstance(found, scan.ScanState) else scan.ScanState()
        self.offered_fix = None                            # the fix Jarvis just offered ("fix it" = yes)
        self.claude_minding = False                        # watching Claude while you're away
        self.from_ai = False                               # doing a command the AI suggested
        self.requests = request_ids.RequestTracker()       # V17: every request gets its own number
        self.pending_heard: list = []                      # said while Jarvis was busy: handled next
        self.heard_now = None                              # the sentence being handled now
        self.last_wake_at = 0.0
        self.interrupted_reply = ""                        # what was left unsaid when you cut in ("continue")
        self.repeat_asks = 0                               # "say that again?" in a row
        self.last_said = ("", 0.0)                         # Jarvis's last line and when it ended (echo check)
        self.player = spotify.Player(spotify.SongBook(SONGS_FILE), open_spotify_link, spotify_installed,
                                     online=is_online, press_play=lambda: press_media_key(VK_MEDIA_PLAY_PAUSE))

    # --- helpers
    @property
    def name(self) -> str:
        """'sir', and now and then 'my lord'."""
        sir = self.s["call_me"] or "sir"
        lord = str(self.s["also_call_me"] or "").strip()
        if self.s["address_me_as_lord"] and lord and random.random() < 0.4:
            return lord
        return sir

    def all_names(self) -> list[str]:
        names = [self.s["call_me"] or "sir"]
        lord = str(self.s["also_call_me"] or "").strip()
        if self.s["address_me_as_lord"] and lord and lord not in names:
            names.append(lord)
        return names

    def say(self, text: str) -> None:
        """Speak, unless you've just interrupted: then Jarvis stays quiet and listens."""
        if self.hushed:
            log.info("(not said, you were talking) %s", text)
            return
        self.voice.say(text)
        self.last_said = (text, time.monotonic())
        if getattr(self.voice, "was_interrupted", False):
            self.hushed = True
            self.interrupted_reply = getattr(self.voice, "unsaid", "") or text

    def is_my_echo(self, heard, within: float = 4.0) -> bool:
        """Jarvis's own voice heard back through the microphone, not you. Only checked straight
        after he spoke, or when the 'interruption' came while he was speaking."""
        said, when = getattr(self, "last_said", ("", 0.0))
        if not said:
            return False
        recent = getattr(heard, "barged", False) or time.monotonic() - when < within
        return recent and hearing.is_echo(str(heard), said)

    ACKS = ["Okay, sure, {n}!", "Okay, sure, {n}!", "On it, {n}!", "Right away, {n}!", "Sure thing, {n}!",
            "Of course, {n}!"]

    def wake(self, boot: bool = False) -> None:
        self.active = True
        self.last_wake_at = time.monotonic()
        self.set_ears_asleep(False)
        self.told_ai_trouble = False
        self.last_activity = time.monotonic()
        threading.Thread(target=self.brain.warm_up, daemon=True).start()
        if boot:
            self.boot_show()
        if self.orb:
            self.orb.show()
            self.orb.set_mode("listening")

    def boot_show(self) -> None:
        """The full-screen 'systems loading' sequence with its sound, before the orb appears."""
        state = getattr(self.orb, "boot", None) if self.orb else None
        if state is None or not self.s["boot_animation"]:
            return
        try:
            seconds = max(2.0, min(12.0, float(self.s["boot_seconds"] or 7)))
        except (TypeError, ValueError):
            seconds = 7.0
        mute = getattr(self.ears, "mute", None)
        if mute:
            mute(True)
        try:
            samples = rate = None
            if self.s["boot_sound"]:
                try:
                    import boot

                    samples, rate = boot.boot_sound(seconds), boot.RATE      # made before the picture starts,
                except Exception:                                           # so the boom lands on the blast
                    log.exception("boot sound failed")
            state.start(seconds, self.name)
            if samples is not None:
                try:
                    self.voice.play_raw(samples, rate)
                except Exception:
                    log.exception("boot sound failed")
            left = state.started + seconds - time.monotonic()
            if left > 0:
                time.sleep(left)
        finally:
            if mute:
                mute(False)

    def go_to_sleep(self) -> None:
        self.active = False
        self.set_ears_asleep(True)
        self.brain.reset()
        if self.orb:
            self.orb.hide()
        log.info("Jarvis is asleep; waiting for the wake phrase")

    # --- hearing: focused on the wake phrases while asleep, "Mm hmm" while you talk
    def wake_phrases(self) -> list[str]:
        return [p for p in (self.s["wake_phrase"], self.s["song_phrase"]) if p]

    def set_ears_asleep(self, asleep: bool) -> None:
        ears = self.ears
        if ears is None or not hasattr(ears, "set_sleeping"):
            return
        try:
            if asleep and self.s["wake_word_focus"] is not False:
                ears.set_wake_phrases(wake_grammar(self.wake_phrases(), list(self.s["name_sound_alikes"] or [])))
            else:
                ears.set_wake_phrases(None)
            ears.set_sleeping(asleep)
            ears.backchannel = None if asleep else self.nod
        except Exception:
            log.exception("couldn't switch the listening mode")

    def nod(self) -> None:
        if self.active and self.s["listening_sounds"] is not False and hasattr(self.voice, "backchannel"):
            self.voice.backchannel()

    def apply_hearing_settings(self) -> None:
        ears = self.ears
        if ears is None:
            return
        if hasattr(ears, "interrupt_sensitivity"):
            ears.interrupt_sensitivity = str(self.s["interrupt_sensitivity"] or "normal")
        if hasattr(ears, "boost"):
            ears.boost.setting = self.s["mic_boost"]
        if hasattr(ears, "wake_min_conf"):            # V17: how sure Jarvis must be it heard "Hey Jarvis"
            level = str(self.setting("wake_sensitivity", "normal")).strip().lower()
            ears.wake_min_conf = {"low": 0.65, "high": 0.35}.get(level, 0.5)
        self.set_ears_asleep(not self.active)

    def is_song_phrase(self, text: str) -> bool:
        words = set(normalize(text).split())
        if self.s["song_phrase"] and matches_phrase(text, self.s["song_phrase"], threshold=0.7):
            return True
        return bool(words & {"daddy", "daddy's", "dad", "papa"}) and bool(words & {"home", "hom", "homes"}) \
            and bool(words & {"wake", "wakeup", "awake", "up", "jarvis"})

    GREETINGS = {"hey", "hay", "hei", "heh", "a", "hi", "ok", "okay"}
    _WAKE_WORDS = re.compile(r"\b(wake ?up|wakeup|awake|wake|up|please|now|buddy)\b")

    def wake_call(self, text: str) -> tuple[bool, str]:
        """'Hey Jarvis' (and 'Hey Jarvis, wake up'), with close mishearings. Returns (is it, the rest):
        'Hey Jarvis, what time is it?' -> (True, 'what time is it'). 'Jarvis, wake me up at seven'
        and plain 'Jarvis' are not wake calls."""
        words = normalize(text).split()
        if not words:
            return False, ""
        phrase = normalize(self.s["wake_phrase"] or "hey jarvis")
        if not re.search(r"\bjarvis\b", phrase):           # a wake phrase of his own choosing
            ok = matches_phrase(text, phrase) and len(words) <= len(phrase.split()) + 3
            return ok, ""
        found, rest = find_hotword(text, [*(self.s["name_sound_alikes"] or []), "jarvis"])
        if not found:
            return False, ""
        rest_words = rest.split()
        lead = self.GREETINGS | {"wake", "up", "wakeup", "awake", "please", "now", "and", "then"}
        while rest_words and rest_words[0] in lead:
            rest_words.pop(0)                                # "hey" / "wake up and" before the ask
        rest = " ".join(rest_words)
        leftover = [w for w in self._WAKE_WORDS.sub(" ", rest).split() if w not in self.GREETINGS]
        greeted = words[0] in self.GREETINGS
        woke = bool(re.search(r"\b(wake ?up|wakeup|awake)\b", " ".join(words)))
        if not leftover:
            return greeted or woke, ""
        if greeted and words[1:2] and words[1] not in self.GREETINGS:
            return True, rest                                # "hey jarvis, open chrome"
        return False, ""

    def is_wake_phrase(self, text: str) -> bool:
        ok, rest = self.wake_call(text)
        return ok and not rest

    def sing_song(self) -> None:
        words = str(self.s["song_words"] or "All hail to King Kabir, sir!")
        if hasattr(self.voice, "sing"):
            self.voice.sing(words)
            self.last_said = (words, time.monotonic())
            if getattr(self.voice, "was_interrupted", False):
                self.hushed = True
        else:
            self.say(words)

    def sleep_after(self) -> float:
        try:
            minutes = float(self.s["go_back_to_sleep_after_minutes"])
        except (TypeError, ValueError):
            minutes = 3.0
        return max(0.5, minutes) * 60

    def ask_yes_no(self, question: str) -> bool:
        if self.hushed:                                     # you're talking: never take that as a yes
            return False
        self.say(question)
        if self.hushed or not self.ears:
            return False
        heard = self.ears.listen(timeout=6) or ""
        if heard and not self.is_owner(heard):
            log.info("ignored a yes/no answer from another voice")
            return False
        words = set(normalize(heard).split())
        return bool(words & {"yes", "yeah", "yep", "sure", "confirm", "do", "go", "affirmative"}) \
            and not words & {"no", "don't", "cancel", "stop", "nope"}

    def ask_and_listen(self, question: str, timeout: float = 7, pause: float | None = None) -> str:
        """Ask something and return the owner's spoken answer ('' if nothing was heard)."""
        if self.hushed:
            return ""
        self.say(question)
        if self.hushed or not self.ears:
            return ""
        try:
            heard = self.ears.listen(timeout=timeout, pause=pause) or ""
        except TypeError:                                    # simple test microphones
            heard = self.ears.listen(timeout=timeout) or ""
        if heard and not self.is_owner(heard):
            log.info("ignored an answer from another voice")
            return ""
        return normalize(heard)

    def save_setting(self, field: str, value: str) -> None:
        try:
            write_settings_values({field: value})
            self.s.reload(force=True)
        except Exception:
            log.exception("couldn't save %s", field)

    # --- the home routine (a greeting only: Jarvis opens nothing by itself)
    def home_routine(self) -> None:
        now = _dt.datetime.now()
        greeting = (self.s["home_routine_greeting"] or "Welcome home, {name}.")
        try:
            line = greeting.format(name=self.name, time=spoken_time(now))
        except Exception:
            line = greeting
        self.say(f"{part_of_day(now)}. {line}")
        if self.memory and self.s["remember_last_session"] and not self.memory.recapped:
            self.memory.recapped = True
            recap = self.memory.recap(now)
            if recap:
                self.say(recap)
        if self.needs_enrollment():
            self.enroll_voice(first_time=True)
        if self.scan_due():
            self.start_scan(start_up=True)
        self.mention_hearing()
        if not self.brain.available():
            self.say(f"To answer any question, I need a ChatGPT, Claude or Gemini key, {self.name}. "
                     "Double-click Jarvis AI key on your desktop to paste one.")
        self.say(random.choice([f"What can I do for you, {self.name}?", f"How can I help, {self.name}?",
                                "What would you like me to do?"]))

    REPAIR_EVERY = 12 * 3600                           # try the hearing install by himself at most this often

    def mention_hearing(self) -> None:
        """Once per start: if the sharper hearing (Whisper) isn't working, Jarvis installs it
        himself in the background (at most every 12 hours), because without it he mishears far
        more often."""
        if getattr(self, "told_hearing", False) or self.ears is None:
            return
        note = getattr(self.ears, "hearing_note", None)
        if note not in ("missing", "failed"):
            return
        self.told_hearing = True
        tried = float(whisper_status().get("checked") or 0)
        if time.time() - tried >= self.REPAIR_EVERY:
            self.repair_hearing(auto=True)
        else:
            self.say(f"One thing, {self.name}: my sharper hearing couldn't be installed earlier, so I may "
                     "mishear you. Say fix your hearing and I'll try again.")

    def repair_hearing(self, auto: bool = False) -> None:
        """Install the sharper hearing in the background, then start using it. Nothing for you to do."""
        if getattr(self, "repairing_hearing", False):
            self.say(f"I'm already installing my sharper hearing, {self.name}. I'll tell you when it's ready.")
            return
        if self.ears is None:
            return
        self.repairing_hearing = True
        if auto:
            self.say(f"One thing, {self.name}: my sharper hearing isn't working yet, so I'm installing it now in "
                     "the background. It's a free download and takes a few minutes. I'll tell you when it's ready.")
        else:
            self.say(f"Installing my sharper hearing now, {self.name}. It takes a few minutes; "
                     "I'll tell you when it's ready.")

        def work():
            try:
                ok, reason = run_whisper_install()
                if ok:
                    setup_whisper(self.ears, self.s)
                    ok = getattr(self.ears, "hearing_note", None) is None and getattr(self.ears, "whisper", None)
                if ok:
                    log.info("Hearing: SHARP after the repair")
                    self.pending.put(f"say:My sharper hearing is ready, {self.name}. I'll understand you much better now.")
                else:
                    log.warning("Hearing repair didn't work: %s", reason)
                    self.pending.put(f"say:I couldn't install my sharper hearing, {self.name}. The reason is in my "
                                     "log, and I'll try again later by myself.")
            except Exception:
                log.exception("hearing repair failed")
            finally:
                self.repairing_hearing = False
        threading.Thread(target=work, name="hearing-repair", daemon=True).start()

    # --- whose voice is it?
    def voice_check_on(self) -> bool:
        return bool(self.s["only_my_voice"]) and bool(self.ears and getattr(self.ears, "spk_model", None)) \
            and self.voiceprint is not None

    def needs_enrollment(self) -> bool:
        return self.voice_check_on() and not self.voiceprint.enrolled

    def is_owner(self, heard, lenient: bool = False) -> bool:
        """Is this your voice? `lenient` for the wake phrases: a sleepy or far-away voice still counts."""
        if not self.voice_check_on() or not self.voiceprint.enrolled:
            return True
        spk, frames = getattr(heard, "spk", None), getattr(heard, "frames", 0)
        if not spk:
            return True
        if frames < VoicePrint.MIN_FRAMES and not (lenient and frames >= VoicePrint.MIN_FRAMES // 2):
            return self.active                    # too short to judge: fine mid-conversation only
        score = self.voiceprint.score(spk)
        strictness = "relaxed" if lenient else self.s["voice_match_strictness"]
        need = self.voiceprint.threshold(strictness)
        log.info("voice match %.2f (needs %.2f)", score, need)
        return score >= need

    def enroll_voice(self, first_time: bool = False) -> None:
        if not (self.ears and getattr(self.ears, "spk_model", None)):
            self.say(f"I can't learn voices on this laptop yet, {self.name}. Running the installer again "
                     "should fix that.")
            return
        intro = ("Before we start, let me learn your voice, so I only listen to you." if first_time
                 else "Let's learn your voice.")
        self.say(f"{intro} Please repeat each sentence after me.")
        samples: list[list[float]] = []
        for phrase in self.ENROLL_PHRASES:
            for _attempt in range(2):
                self.say(phrase)
                heard = self.ears.listen(timeout=8)
                if heard and getattr(heard, "spk", None) and getattr(heard, "frames", 0) >= VoicePrint.MIN_FRAMES:
                    samples.append(heard.spk)
                    break
                self.say("Once more, please.")
        if len(samples) >= 3:
            self.voiceprint.learn(samples)
            self.say(f"Thank you, {self.name}. I know your voice now, and I'll ignore other voices.")
            log.info("learned the owner's voice from %d samples", len(samples))
        else:
            self.say(f"I couldn't hear that well enough, {self.name}. Say 'learn my voice' to try again. "
                     "Until then I'll answer any voice.")
        self.last_activity = time.monotonic()

    # --- one sentence heard
    def on_heard(self, text: str) -> None:
        conf, engine = getattr(text, "conf", None), getattr(text, "engine", "")
        log.info("HEARD%s: %s%s", "" if self.active else " (asleep)", text,
                 f"  (sure {conf:.2f}, {engine})" if conf is not None else (f"  ({engine})" if engine else ""))
        self.hushed = False                          # you've finished: Jarvis may talk again
        if getattr(text, "barged", False) and self.is_my_echo(text):
            log.info("ignored: that was Jarvis's own voice from the speakers, not you")
            return
        self.heard_now = text
        song = self.is_song_phrase(text)
        called, rest = (False, "") if song else self.wake_call(text)
        if called and not rest and not self.active and getattr(text, "more", False) \
                and getattr(text, "audio", None) and hasattr(self.ears, "transcribe"):
            # asleep, Jarvis only listens for the wake phrase; it came with more words, so hear the
            # whole sentence again: "Hey Jarvis, what's the time?"
            try:
                whole = self.ears.transcribe(text.audio, getattr(text, "rate", 16000))
            except Exception:
                log.exception("couldn't hear the rest of the wake sentence")
                whole = ""
            if whole:
                log.info("HEARD (the whole wake sentence): %s", whole)
                again, more = self.wake_call(whole)
                if again and more:
                    rest = more
        wake = song or (called and (not rest or not self.active))
        if not self.is_owner(text, lenient=wake):
            log.info("ignored: not your voice")
            return
        if song:
            was_asleep = not self.active
            if was_asleep:
                self.wake(boot=True)
            self.sing_song()
            if was_asleep and not self.hushed:
                self.home_routine()
            self.last_activity = time.monotonic()
            return
        if wake:
            if self.active:
                if isinstance(text, Heard) and time.monotonic() - self.last_wake_at < 1.5:
                    # the microphone sometimes hands over the same wake phrase twice
                    log.info("ignored: the wake phrase heard twice at once")
                    return
                self.last_wake_at = time.monotonic()
                self.say(f"I'm right here, {self.name}.")
            elif rest:                               # "Hey Jarvis, what's the time?" while asleep
                self.wake(boot=True)
                self.run_request(rest, text)
            else:
                self.wake(boot=True)
                self.home_routine()
            self.last_activity = time.monotonic()
            return
        if not self.active:
            return                                   # stay quiet until the wake phrase
        found, rest = find_hotword(text, [*(self.s["name_sound_alikes"] or []), "jarvis"])
        if found and not rest.strip():
            self.say(random.choice([f"Yes, {self.name}?", f"I'm listening, {self.name}."]))
            self.last_activity = time.monotonic()
            return
        self.run_request(rest if found else text, text)
        self.last_activity = time.monotonic()

    def run_request(self, command: str, heard=None) -> None:
        """One request, with its own number: a newer one cancels it, and only the newest may speak."""
        if self.requests.is_duplicate(command, window=1.5):
            log.info("ignored: the same request again straight away: %s", command)
            return
        engine = getattr(heard, "engine", "")
        req = self.requests.new(command, getattr(heard, "conf", None), engine,
                                getattr(self.ears, "last_hear_seconds", None) if engine == "whisper" else None)
        try:
            self.handle(command)
        except Exception:
            req.status = "error"
            raise
        finally:
            if heard is not None and hasattr(heard, "audio"):
                heard.audio = None                   # never keep your voice longer than needed
            self.requests.finish(req)

    def unsure_of(self, c: str) -> bool:
        """Before a sentence goes to the AI: was it heard well enough? If not, ask again instead
        of answering a guess."""
        if self.from_ai:
            return False
        heard = self.heard_now
        conf = getattr(heard, "conf", None)
        try:
            need = float(self.setting("ask_again_below", 0.5))
        except (TypeError, ValueError):
            need = 0.5
        low = conf is not None and conf < need
        cut = hearing.sounds_unfinished(c) and normalize(str(heard or "")).endswith(c)
        if not (low or cut):
            self.repeat_asks = 0
            return False
        req = self.requests.current
        if req is not None:
            req.route = "asked to repeat" + (f" (sure {conf:.2f})" if low else " (sounded cut off)")
        self.repeat_asks += 1
        n = self.name
        if self.repeat_asks >= 3:
            self.repeat_asks = 0
            self.say(f"I'm having trouble hearing you, {n}. Speaking a little closer to the microphone may help.")
        elif low:
            self.say(random.choice([f"Sorry, {n}, I didn't quite catch that. Could you say it again?",
                                    f"Pardon, {n}? Say that once more."]))
        else:
            self.say(f"Sorry, {n}, I think I missed the end of that. Could you say it again?")
        return True

    _FACT_QUESTION = re.compile(
        r"^(?:(?:please|can you|could you|do you know|hey|ok|okay|so|and|jarvis)\s+)*"
        r"(?:who|what|what's|whats|where|where's|when|which|whose|how (?:many|much|old|tall|big|far|long|high|"
        r"deep|fast)|tell me about|tell me something about|define|explain|meaning of|is|are|was|were|did|does)\b")

    def ask_brain(self, question: str) -> str:
        """Ask the AI on behalf of the current request, so a cancelled question leaves no trace."""
        import inspect

        ask = self.brain.ask
        try:
            takes_request = "request" in inspect.signature(ask).parameters
        except (TypeError, ValueError):
            takes_request = False
        return ask(question, request=self.requests.current) if takes_request else ask(question)

    def answer_question(self, question: str) -> str:
        """The AI first; if it can't answer, Wikipedia; only if nothing works, one plain line."""
        n = self.name
        wiki: dict = {}
        looker = None
        ai_only = self.s["ai_answers_everything"] is not False
        if not ai_only and self._FACT_QUESTION.match(normalize(question)):
            def look():                                      # ready in case the AI can't answer
                try:
                    wiki["answer"] = answers.wiki_answer(question)
                except Exception as exc:
                    log.info("Wikipedia lookup failed: %s", exc)
            looker = threading.Thread(target=look, daemon=True)
            looker.start()
        reply = self.ask_brain(question) if self.brain.available() else None
        if reply and not getattr(self.brain, "last_failed", False):
            return reply
        if ai_only:
            maths = answers.solve_maths(question.lower())        # sums still work when the AI is busy
            if maths:
                return maths
        if looker is not None:
            looker.join(10)
            found = wiki.get("answer")
            if found:
                return f"According to Wikipedia, {found}"
        if self.brain.available() and self._FACT_QUESTION.match(normalize(question)):
            self.offer_google = question                      # then: "Shall I open Google for that?"
        if self.told_ai_trouble:
            return f"I couldn't find an answer to that one, {n}."
        self.told_ai_trouble = True
        if reply:
            return reply
        if ai_only:
            return (f"I can do sums, the weather and the time, {n}. To answer everything else I need "
                    "a ChatGPT, Claude or Gemini key. Double-click Jarvis AI key on the desktop and paste one in.")
        return (f"I can answer maths, weather, the time and facts from Wikipedia, {n}. For everything else I need "
                "a ChatGPT, Claude or Gemini key. Double-click Jarvis AI key on the desktop and paste one in.")

    def think(self, question: str, job=None) -> None:
        """Work out an answer, keeping the user company if it takes a moment. V17: the answer belongs
        to one request; if you stop it or ask something new meanwhile, the old answer is dropped."""
        if self.orb:
            self.orb.set_mode("thinking")
        req = self.requests.current
        if req is not None:
            req.route = "AI" if job is None else "task"
            req.mark("thinking")
        box: dict = {}

        def work():
            try:
                box["answer"] = job() if job else self.answer_question(question)
            except Exception:
                log.exception("answer failed")
                box["answer"] = f"Something went wrong there, {self.name}. Please ask me again."

        if job is None and not is_online():
            self.say(f"I'm offline right now, {self.name}, so I can't look that up. Apps, Spotify songs I've "
                     "played before, the time, sums and laptop controls all still work.")
            if self.orb:
                self.orb.set_mode("listening")
            return
        t = threading.Thread(target=work, daemon=True)
        t.start()
        busy_ears = getattr(self.ears, "listen_while_busy", None) if job is None else None
        if self.s["quick_reply"] is not False:
            t.join(0.25)                                     # instant answers need no "just a sec"
            if t.is_alive():
                self.say(random.choice(self.ACKS).format(n=self.name))
                if self.hushed and busy_ears:
                    # Something cut the "Okay, sure" short. It may be you, or only Jarvis's own voice
                    # from the speakers. Keep working on the answer and listen: what you actually said
                    # decides (a new question or "stop" cancels; his own echo changes nothing).
                    log.info("the acknowledgement was cut short; still answering, listening for you")
                    self.hushed = False
                elif self.hushed:                            # you started talking: listen to you instead
                    if req is not None:
                        req.cancel("you started talking")
                    return
                if self.orb:
                    self.orb.set_mode("thinking")
        try:
            wait = float(self.setting("ai_timeout_seconds") or 60)
        except (TypeError, ValueError):
            wait = 60.0
        wait = min(max(wait, 10.0), 180.0)
        deadline = time.monotonic() + wait
        while t.is_alive() and time.monotonic() < deadline:
            if not busy_ears:
                t.join(0.1)
                continue
            t.join(0.05)
            heard = busy_ears(timeout=0.15)                  # you may talk while Jarvis thinks
            if heard and self.cuts_in(heard, req):
                if self.orb:
                    self.orb.set_mode("listening")
                return
        if t.is_alive():
            if req is not None:
                req.cancel("took too long")
            answer = f"That took too long, {self.name}. Please ask me again."
        else:
            answer = box.get("answer") or f"That took too long, {self.name}. Please ask me again."
        if req is not None and req.cancelled.is_set():
            if req.why != "took too long":
                log.info("dropped the answer to request #%d (%s)", req.id, req.why)
                return
        if req is not None:
            req.mark("answered")
        command = self.command_in_answer(answer) if job is None and not self.from_ai else None
        if command:
            log.info("The AI gave a laptop command; doing it: %s", command)
            self.from_ai = True                              # only once: no going round in circles
            try:
                self.handle(command)
            finally:
                self.from_ai = False
            return
        self.say(answer)
        if job is None:
            self.maybe_offer_google(question, answer)

    _UNSURE = re.compile(r"\b(real[- ]time|live (data|information|updates)|(can't|cannot|can not|don't|do not|unable to) "
                         r"(browse|search|access|check|look up|see)|as of my (last|latest)|my (knowledge|training)|"
                         r"not sure|i don't know|i'm afraid i (can't|don't))\b", re.I)

    def setting(self, name: str, default=None):
        """A setting that may be missing from an older settings file."""
        try:
            value = self.s[name]
        except (KeyError, TypeError):
            return default
        return default if value is None else value

    def cuts_in(self, heard, req) -> bool:
        """Something you said while Jarvis was thinking. 'Stop' cancels the question; a new
        question cancels it too and is answered next. Unclear sounds and other voices change nothing."""
        if self.is_my_echo(heard):
            log.info("heard while thinking, only Jarvis's own voice: ignored (%s)", heard)
            return False
        if not self.is_owner(heard):
            log.info("heard while thinking, not your voice: ignored")
            return False
        try:
            need = float(self.setting("ask_again_below") or 0.5)
        except (TypeError, ValueError):
            need = 0.5
        conf = getattr(heard, "conf", None)
        if conf is not None and conf < need and not hearing.is_stop_phrase(str(heard)):
            log.info("heard while thinking, too unclear to act on (sure %.2f): %s", conf, heard)
            return False
        if hearing.is_stop_phrase(str(heard)):
            if req is not None:
                req.cancel("you said stop")
            log.info("stopped thinking: you said %r", str(heard))
            return True
        if req is not None:
            req.cancel("you asked something new")
        log.info("new request while thinking: %s", heard)
        self.pending_heard.append(heard)
        return True

    def maybe_offer_google(self, question: str, answer: str) -> None:
        """When the AI had no answer, or nothing current, offer Google on the screen."""
        unsure = self.offer_google == question or (bool(self._UNSURE.search(answer or ""))
                                                   and bool(self._FACT_QUESTION.match(normalize(question))))
        self.offer_google = None
        if not unsure or not self.ears:
            return
        if self.ask_yes_no(f"Shall I open Google for that, {self.name}?"):
            open_target("https://www.google.com/search?q=" + quote_plus(question))
            self.say(f"Here's what Google has, {self.name}.")

    # --- commands
    _POLITE = re.compile(r"^(?:(?:please|can you|could you|would you|will you|hey|ok|okay|so|and|now|um|uh)\s+)+")

    def handle(self, raw: str) -> None:
        t = normalize(raw)
        n = self.name
        if not t:
            return
        c = self._POLITE.sub("", t).strip()            # the command part, without "please / can you"
        c = re.sub(r"\s+(please|for me|now)$", "", c)
        words = c.split()
        heard = self.heard_now
        if hearing.is_stop_phrase(c) and (c != "stop" or getattr(heard, "barged", False)):
            req = self.requests.current
            if req is not None:
                req.route = "stop and listen"
            log.info("stopped; listening")              # say nothing: you're about to talk
            if self.orb:
                self.orb.set_mode("listening")
            return
        if hearing.is_continue_phrase(c):
            if self.interrupted_reply:
                rest_of_it, self.interrupted_reply = self.interrupted_reply, ""
                self.say(rest_of_it)
            else:
                self.say(f"There's nothing left to continue, {n}.")
            return
        if not self.from_ai:
            self.interrupted_reply = ""              # a new request: the old answer never comes back
        if len(words) >= 2 and not re.search(r"\b(sleep|that's all|goodbye|forget|thank)\b", c):
            self.remember_asked(raw)

        if re.search(r"\b(go to sleep|go back to sleep|that's all|that is all|goodbye|good bye|"
                     r"stop listening|good night|bye jarvis|sleep mode)\b", t) or c in ("sleep", "bye"):
            self.say(random.choice([f"Very good, {n}. I'll be here when you need me.", f"As you wish, {n}.",
                                    f"Always a pleasure, {n}."]))
            self.go_to_sleep()
            return

        if c in ("thanks", "thank you", "thank you jarvis", "thanks jarvis", "cheers", "great", "perfect",
                 "nice", "awesome", "good job", "well done"):
            self.say(random.choice([f"My pleasure, {n}.", f"Anytime, {n}.", "Happy to help."]))
            return

        if c in ("never mind", "nevermind", "cancel", "forget it", "nothing", "cancel that", "forget that"):
            self.say(f"Of course, {n}.")
            return

        if re.search(r"\b(fix|repair|install|reinstall|update|set up|setup)\s+(your |the |my )?(sharper )?"
                     r"(hearing|ears|whisper)\b", c):
            self.repair_hearing()
            return

        if answers.asks_who_made_you(c):
            line = str(self.setting("made_by_line") or "").strip() or \
                "I was made by Kabir Sir. His name is Kabir Singh, also known as Madhvendra Singh."
            try:
                line = line.format(n=n)
            except (KeyError, IndexError, ValueError):
                pass
            req = self.requests.current
            if req is not None:
                req.route = "local"
            self.say(line)
            return

        if re.search(r"\b(shut yourself down|turn yourself off|exit jarvis|quit jarvis|close jarvis)\b", t):
            self.say(f"Shutting myself down. Goodbye, {n}.")
            self.running = False
            return

        if re.match(r"(what('s| is) the time|what time is it|tell me the time|the time|time)( now| right now)?$", c):
            self.say(f"It's {spoken_time()}, {n}.")
            return

        day = answers.date_answer(c)
        if day:
            self.say(day)
            return

        maths = answers.solve_maths(raw.lower())
        if maths and self.s["ai_answers_everything"] is not False and self.brain.available():
            self.think(raw)                              # the AI answers; the exact sum is the backup
            return
        if maths:
            self.say(f"{maths[:-1]}, {n}." if maths.endswith(".") and "afraid" not in maths else maths)
            return

        new_name = answers.told_my_name(c)
        if new_name:
            self.save_setting("your_name", new_name)
            self.say(f"Nice to meet you, {new_name}. I'll remember that.")
            return

        if answers.asks_my_name(c):
            who = (self.s["your_name"] or "").strip()
            if not who:
                heard = self.ask_and_listen(f"I don't know your name yet, {n}. What's your name?")
                heard = re.sub(r"^(?:my name is|my name's|i am|i'm|it's|it is|call me)\s+", "", heard).strip()
                heard = re.sub(r"\b(sir|jarvis|please)\b", "", heard).strip()
                if heard and len(heard.split()) <= 3:
                    who = heard.title()
                    self.save_setting("your_name", who)
                    self.say(f"Nice to meet you, {who}. I'll remember that.")
                else:
                    self.say(f"I didn't catch that, {n}. Say my name is, and then your name.")
                return
            self.say(f"Your name is {who}.")
            return

        m = re.match(r"(?:my city is|i live in|i stay in|set my city to)\s+([a-z][a-z .'-]{1,40})$", c)
        if m:
            self.save_setting("your_city", m.group(1).title())
            self.say(f"Got it, {n}. I'll give you the weather for {m.group(1).title()}.")
            return

        if re.match(r"(what('s| is) (the date|today's date|the date today)|what day is (it|today)|"
                    r"what's today|today's date|what is today)$", c):
            self.say(_dt.datetime.now().strftime("It's %A, the %d of %B.").replace(" the 0", " the "))
            return

        if re.match(r"(learn|teach you|relearn|train) (my|me|to recognise my|to recognize my) ?voice( again)?$", c) \
                or c in ("learn my voice again", "teach you my voice"):
            if self.voiceprint is None:
                self.say(f"I can't learn voices on this laptop yet, {n}.")
            else:
                self.enroll_voice()
            return

        if re.match(r"(what did i do|what was i doing|remind me what i (did|was doing))( last time| before)?$", c):
            recap = self.memory.recap() if self.memory else None
            self.say(recap or f"I don't have anything from last time, {n}.")
            return

        if re.match(r"(forget|delete|clear) (what i did|my last session|my history)( last time)?$", c):
            if self.memory:
                self.memory.forget()
            self.say(f"Done, {n}. I've forgotten your last session.")
            return

        if re.match(r"(run (the |my )?(home )?routine|(start |do )?(the |my )?home routine)$", c):
            self.home_routine()
            return

        song = spotify.spotify_request(c)
        if song is None and str(self.s["play_music_on"] or "").lower() == "spotify":
            m = re.match(r"(?:play|put on)\s+(.+)$", c)
            if m and not re.search(r"\b(on|in) youtube$", c) and m.group(1) not in ("next", "pause", "it"):
                song = spotify.clean_song(m.group(1))
        if song is not None:
            self.play_on_spotify(song, video=bool(re.search(r"\b(video|podcast|episode)\b", c)))
            return

        if re.match(r"(?:refresh|update|reload|rescan|scan)(?: my| the)? apps?(?: list)?$|find (?:all )?my apps$", c):
            self.refresh_apps()
            return

        m = re.match(r"(?:play|put on)\s+(.+?)(?:\s+on\s+youtube)?$", c)
        if m and m.group(1) not in ("music", "the music", "it", "next", "something", "pause"):
            q = m.group(1)
            open_target("https://www.youtube.com/results?search_query=" + quote_plus(q))
            self.say(f"Pulling up {q} on YouTube, {n}.")
            return

        m = re.match(r"(?:search(?: google)?(?: for)?|google|look up)\s+(.+)$", c)
        if m:
            q = m.group(1)
            open_target("https://www.google.com/search?q=" + quote_plus(q))
            self.say(f"Here's what Google has for {q}.")
            return

        # ---- the laptop health scan, and looking after Claude
        if self.scan_command(c):
            return
        if self.claude_command(c):
            return

        # ---- phone alerts
        if self.phone_command(c):
            return

        # ---- laptop control
        wa = self.whatsapp_request(c)
        if wa is not None:
            self.whatsapp_message(*wa)
            return

        if c in control.SHORTCUTS:
            control.press(*control.SHORTCUTS[c])
            self.say(random.choice(["Done.", f"Done, {n}.", "There you go."]))
            return

        m = re.match(r"(?:press|hit|tap)(?: the)? (enter|tab|escape|esc|backspace|delete|space|up|down|left|right|"
                     r"home|end|page up|page down)(?: key)?(?: (\w+) times)?$", c)
        if m:
            times = {"two": 2, "three": 3, "four": 4, "five": 5, "2": 2, "3": 3, "4": 4, "5": 5}.get(m.group(2) or "", 1)
            for _ in range(times):
                control.press(m.group(1))
            return

        m = re.match(r"(?:type|dictate)(?: this| that| the following| out)? (.+)$", c)
        if m and not re.search(r"\b(message|text|whatsapp)\b.*\bto\b", c):
            words_ = m.group(1).strip()
            control.type_text(words_[:1].upper() + words_[1:])
            self.say(random.choice(["Typed.", f"Typed, {n}.", "Done."]))
            return

        m = re.match(r"(?:create|make)(?: a)?(?: new)? folder(?: called| named)? (.+?)"
                     r"(?: on (?:the |my )?desktop| in (?:my )?(documents|downloads|desktop|pictures|videos|music))?$", c)
        if m:
            where = control.find_folder(m.group(2) or "desktop") or control.HOME
            name = re.sub(r'[<>:"/\\|?*]', "", m.group(1)).strip().title()
            if not name:
                self.say(f"What should the folder be called, {n}?")
                return
            target = where / name
            try:
                target.mkdir(parents=False, exist_ok=True)
                open_target(str(target))
                self.say(f"I've made the folder {name} in {where.name or 'your user folder'}, {n}.")
            except OSError as exc:
                log.warning("mkdir failed: %s", exc)
                self.say(f"I couldn't make that folder, {n}.")
            return

        m = re.match(r"(?:open|show|show me|go to)(?: my| the)? (.+?)(?: folder| directory| drive)$", c) or \
            re.match(r"(?:open|show|show me|go to)(?: my| the)? (downloads|documents|desktop|pictures|photos|music|"
                     r"videos|screenshots|[c-f] drive)$", c)
        if m:
            spoken = m.group(1) + (" drive" if c.endswith(" drive") and not m.group(1).endswith("drive") else "")
            folder = control.find_folder(spoken)
            if folder and open_target(str(folder)):
                self.say(random.choice([f"Opening {spoken}, {n}.", f"Here's {spoken}, {n}."]))
            else:
                self.say(f"I couldn't find a folder called {spoken}, {n}.")
            return

        m = re.match(r"(?:open|launch|start)\s+(.+)$", c)
        if m and len(words) <= 6:
            what = m.group(1)
            site = re.sub(r"\s+dot\s+", ".", what).replace(" ", "")
            if re.match(r"^[a-z0-9-]+\.[a-z]{2,}(\.[a-z]{2,})?$", site):
                open_target("https://" + site)
                self.say(f"Opening {what}, {n}.")
                return
            opened, label = open_app(what, self.s["apps"] or {})
            if opened:
                self.say_fast(f"Opening {label}, {n}.", random.choice([f"Right away, {n}!", f"On it, {n}!"]))
            else:
                self.say(f"I couldn't find {what} on this laptop, {n}. If it's installed, add it under apps "
                         "in my settings.")
            return

        m = re.match(r"(?:close|quit|exit|kill)\s+(.+)$", c)
        if m and len(words) <= 5:
            self.close_app(m.group(1))
            return

        if re.match(r"(volume up|louder|turn (it|the volume|the sound) up|increase (the )?volume|"
                    r"raise (the )?volume)$", c):
            press_media_key(VK_VOLUME_UP, 5)
            self.say("Louder it is.")
            return
        if re.match(r"(volume down|quieter|turn (it|the volume|the sound) down|decrease (the )?volume|"
                    r"lower (the )?volume)$", c):
            press_media_key(VK_VOLUME_DOWN, 5)
            self.say("Turning it down.")
            return
        if re.match(r"(un)?mute( the)?( sound| volume| audio| laptop)?$", c):
            press_media_key(VK_VOLUME_MUTE)
            return
        if re.match(r"(pause|resume|play|stop)( the)?( music| song| video)?$|play music$", c):
            press_media_key(VK_MEDIA_PLAY_PAUSE)
            return
        if re.match(r"(next|skip)( this)?( the)?( song| track| video)?$", c):
            press_media_key(VK_MEDIA_NEXT)
            return
        if re.match(r"(previous|last|go back)( the)?( song| track| video)$", c):
            press_media_key(VK_MEDIA_PREV)
            return

        if re.match(r"lock (the |my )?(computer|laptop|screen|pc|system)$", c):
            self.say(f"Locking up, {n}.")
            if IS_WINDOWS:
                import ctypes
                ctypes.windll.user32.LockWorkStation()
            return

        if re.match(r"(shut down|shutdown|power off|turn off) (the |my )?(computer|laptop|pc|system)$", c):
            if self.ask_yes_no(f"Shall I shut down the laptop, {n}? Say yes to confirm."):
                self.say(f"Shutting down. Good night, {n}.")
                if IS_WINDOWS:
                    subprocess.Popen(["shutdown", "/s", "/t", "5"], creationflags=0x08000000)
            else:
                self.say("Cancelled.")
            return

        if re.match(r"(restart|reboot) (the |my )?(computer|laptop|pc|system)$", c):
            if self.ask_yes_no(f"Shall I restart the laptop, {n}? Say yes to confirm."):
                self.say("Restarting. See you on the other side.")
                if IS_WINDOWS:
                    subprocess.Popen(["shutdown", "/r", "/t", "5"], creationflags=0x08000000)
            else:
                self.say("Cancelled.")
            return

        if re.search(r"\b(battery|charge level|how much charge)\b", c) and len(words) <= 8:
            self.say(self.battery_report())
            return

        if re.match(r"(take )?(a )?(screenshot|screen shot|capture the screen)$", c):
            self.take_screenshot()
            return

        if answers.is_weather_question(c) and not re.match(r"(open|launch|start|close)\b", c):
            self.weather(c)
            return

        if c in ("hello", "hi", "hey", "hello jarvis", "hi jarvis", "hey jarvis", "you there", "are you there"):
            self.say(random.choice([f"Hello, {n}.", f"At your service, {n}.", f"I'm here, {n}."]))
            return

        if len(words) < 2:
            log.info("ignored (too short to be a question): %s", raw)
            return

        if self.unsure_of(c):                       # V17: never answer a guess
            return

        if not self.brain.available():
            if self._FACT_QUESTION.match(c):
                self.think(raw)
                return
            if re.search(r"\bjoke\b", c):
                self.say(random.choice(JOKES))
                return
            if re.search(r"\b(who are you|introduce yourself|what can you do)\b", c):
                self.say(f"I'm Jarvis, {n}. I can open your apps, search the web, play things on YouTube, "
                         "control the volume, tell the time, lock or shut down the laptop. Give me a ChatGPT, "
                         "Claude or Gemini key and I can answer anything.")
                return
            if self.told_ai_trouble:
                self.say(f"I can't answer that one without an AI key, {n}.")
                return
            self.told_ai_trouble = True
            self.say(f"To answer that, I need a ChatGPT, Claude or Gemini key, {n}. Double-click Jarvis AI key "
                     "on the desktop and paste one in.")
            return

        # anything else -> the AI brain
        self.think(raw)

    _SAY_QUOTE = re.compile(r"\bsay[:,]?\s*[\"\u201c']([^\"\u201d']{3,80})[\"\u201d']", re.I)
    _PLACEHOLDER = re.compile(r"\b(song name|app name|video name|name of|the name|your app|your song|"
                              r"something|xyz|whatever)\b|<|>|\.\.\.")

    def command_in_answer(self, answer: str) -> str | None:
        """When the AI only says 'Say "play Believer on Spotify"', do it instead of reading it out."""
        m = self._SAY_QUOTE.search(answer or "")
        if not m or len(self._SAY_QUOTE.findall(answer)) > 1:
            return None
        cmd = normalize(m.group(1))
        if not cmd or self._PLACEHOLDER.search(m.group(1).lower()):
            return None
        song = spotify.spotify_request(cmd)
        if song:
            return cmd
        if re.match(r"(?:open|launch|start|close|search|google|look up) \w", cmd) and \
                not re.search(r"\b(whatsapp|message|text|send|delete|shut ?down|restart|format)\b", cmd):
            return cmd
        return None

    # --- quick lines, Spotify and the apps list
    def say_fast(self, line: str, ready_line: str) -> None:
        """Say the line if it's ready on the laptop; otherwise say a ready-made one at once and make
        this line in the background, so it's instant next time."""
        voice = self.voice
        if hasattr(voice, "all_cached") and not voice.all_cached(line) and voice.all_cached(ready_line):
            voice.warm(line)
            self.say(ready_line)
        else:
            self.say(line)

    def play_on_spotify(self, song: str, video: bool = False) -> None:
        n = self.name

        def job():
            what, title = self.player.play(song, video=video)
            if what == "playing":
                if title and " - " in title:
                    artist, name = title.split(" - ", 1)
                    title = f"{name} by {artist}"
                return f"Playing {title or song} on Spotify, {n}." if title or song else f"Music's on, {n}."
            if what == "opened":
                if not song:
                    return f"Spotify's open, {n}. Say play, and then a song's name."
                return (f"{title or song.capitalize()} is open in Spotify, {n}, but it hasn't started. "
                        "Press the green play button.")
            if what == "searched":
                return f"I couldn't find {song} exactly, {n}, so Spotify is showing its search. Tap the top song."
            if what == "offline":
                return (f"There's no internet to look that song up, {n}, so I've opened Spotify's search "
                        f"for {song}.")
            return f"The Spotify app isn't on this laptop, {n}, so I've opened it in your browser."

        self.think(song or "spotify", job)

    def refresh_apps(self) -> None:
        n = self.name

        def job():
            INSTALLED.refresh()
            new = sync_app_list(self.s)
            total = len(self.s["apps_added_by_jarvis"] or [])
            if not IS_WINDOWS:
                return f"I can only list apps on Windows, {n}."
            return (f"Done, {n}. I know {total} apps on this laptop" + (f", {new} of them new." if new else ".")
                    + " Say open, and then the app's name.")

        self.think("apps", job)

    # --- WhatsApp, step by step, with a spoken yes before anything is sent
    _WA_TO = re.compile(
        r"^(?:open whatsapp(?: and)? )?(?:send|write|type)(?: a| an)?(?: new)?(?: whatsapp)? (?:text|message|msg)"
        r"(?: on whatsapp)? to (.+?)(?: on whatsapp| in whatsapp)?(?: (?:saying|that) (.+))?$")
    _WA_SHORT = re.compile(r"^(?:whatsapp|text|message)(?: to)? (.+?)(?: on whatsapp)?(?: (?:saying|that) (.+))?$")


    # --- the laptop health scan: looks everywhere, changes nothing until you say yes to each fix
    _SCAN_ASK = re.compile(
        r"\b(?:scan|check|diagnose|analy[sz]e|inspect|health ?check|check ?up)\b.*\b(?:laptop|computer|pc|system|"
        r"device|machine|folders|files|drives?)\b|\bsystem scan\b|\bfull scan\b"
        r"|\bwhy is (?:my |the |this )?(?:laptop|computer|pc|system|game|gaming)\b.*\b(?:slow|laggy|lagging|lag|hanging|"
        r"choppy|stuttering|freezing|heating)\b"
        r"|\b(?:speed up|boost|optimi[sz]e|improve|increase|tune up)\b.*\b(?:laptop|computer|pc|system|fps|"
        r"frame rate|performance|games?|gaming)\b"
        r"|\bmake (?:my |the |this )?(?:laptop|computer|pc|system|games?) (?:faster|quicker|smoother|run faster)\b"
        r"|\b(?:is|are) (?:my |the )?(?:laptop|computer|pc|system) (?:ok|okay|fine|healthy|alright)\b")
    _VIRUS_ASK = re.compile(r"\b(?:scan|check|search|look)\b.*\b(?:virus|viruses|malware|threats?|trojans?|spyware)\b"
                            r"|\b(?:virus|malware|antivirus) (?:scan|check)\b")
    _FIX_WORDS = {"fix it", "fix that", "do it", "do that", "go ahead", "yes fix it", "yes do it", "clean it",
                  "yes please", "yes go ahead", "fix them", "fix all", "apply it", "apply the fix"}

    def scan_due(self) -> bool:
        """The start-up scan: 'daily' (the first wake of the day), 'always' or 'off'."""
        how = str(self.s["scan_on_wake"] or "off").lower()
        if how in ("off", "false", "no", "never") or not (scan.IS_WINDOWS or how == "always"):
            return False
        if self.scan_state.running:
            return False
        if how == "always":
            return True
        try:
            last = float(LAST_SCAN_FILE.read_text().strip())
        except (OSError, ValueError):
            return True
        return _dt.date.fromtimestamp(last) != _dt.date.today()

    def start_scan(self, start_up: bool = False) -> None:
        n = self.name
        if self.scan_state.running:
            self.say(f"The scan is already running, {n}. I'll tell you what I find.")
            return
        self.say(random.choice([f"Running a full system scan, {n}.", f"Scanning the whole laptop now, {n}.",
                                f"Starting a deep scan of the laptop, {n}."]) if not start_up else
                 f"Running my start-up scan of the laptop, {n}. Carry on, I'll report when it's done.")
        self.scan_state.running = True                     # the animation starts at once
        threading.Thread(target=self._scan_worker, name="scan", daemon=True).start()

    def _scan_worker(self) -> None:
        try:
            scan.run_scan(self.scan_state)
        except Exception:
            log.exception("the scan failed")
            self.scan_state.running = False
            self.scan_state.summary = "The scan stopped part way through. Say scan my laptop to run it again."
        try:
            LAST_SCAN_FILE.write_text(str(time.time()))
        except OSError:
            pass
        for f in self.scan_state.findings:
            log.info("scan found: %s (%s)", f.title, f.detail)
        self.pending.put("scan_done")

    def fix_question(self, f) -> str:
        n = self.name
        size = scan.spoken_size(f.size) if f.size else ""
        return {
            "temp": f"Shall I clean the {size} of temporary files, {n}? Files still in use are skipped.",
            "recycle_bin": f"Shall I empty the Recycle Bin, {n}? That deletes the {size} in it for good.",
            "virus_scan": f"Shall I run a quick virus scan with Microsoft Defender, {n}?",
            "power": f"Shall I switch to the High performance power plan, {n}? It uses more battery.",
            "startup": f"Shall I open the start-up apps page, {n}, so you can switch off the ones you don't need?",
            "game_mode": f"Shall I open the Game Mode settings, {n}?",
            "defender_off": f"Shall I open Windows Security, {n}, so you can turn protection back on?",
            "disk": f"Shall I open Storage settings, {n}?",
            "unused_app": f"{f.title.split(':')[0]} hasn't been used in a long time. Shall I open its uninstaller, "
                          f"{n}? It asks you before removing anything.",
            "big_old": f"Shall I open the folder with that big file, {n}, so you can decide?",
            "installers": f"Shall I open your Downloads folder, {n}, so you can pick what to delete?",
        }.get(f.key, f"Shall I {f.fix_label.lower()}, {n}?")

    def report_scan(self) -> None:
        st = self.scan_state
        st.show_report = True
        n = self.name
        self.say(st.summary or f"The scan is done, {n}.")
        fixes = [f for f in st.findings if f.fix and not f.done]
        if not fixes:
            return
        self.say(f"Nothing changes unless you say yes, {n}. Everything is also in the report on your screen.")
        for f in fixes[:3]:
            if self.hushed:
                break
            self.offered_fix = f
            heard = self.ask_and_listen(self.fix_question(f), timeout=7)
            words = set(heard.split())
            if not heard:
                self.say(f"I'll leave the rest in the report, {n}. Say fix it whenever you like.")
                return
            if words & {"no", "nope", "don't", "skip", "later", "leave", "not"}:
                self.say(random.choice([f"Leaving that, {n}.", "Okay, skipping that one."]))
                self.offered_fix = None
                continue
            if words & {"yes", "yeah", "yep", "sure", "do", "go", "okay", "ok", "fix", "clean", "please"}:
                self.do_fix(f)
                continue
            self.handle(heard)                     # something else entirely: just answer it
            return
        self.offered_fix = None

    def do_fix(self, f) -> None:
        self.offered_fix = None
        result = scan.apply_fix(f)
        log.info("fix '%s' (%s): %s", f.title, f.fix, result)
        self.say(f"{result}, {self.name}." if not result.startswith("That didn't") else result)

    def scan_command(self, c: str) -> bool:
        n = self.name
        if self.offered_fix is not None and c in self._FIX_WORDS:
            self.do_fix(self.offered_fix)
            return True
        if self._VIRUS_ASK.search(c):
            self.say(f"Starting a quick virus scan with Microsoft Defender, {n}. Windows Security shows the result "
                     "when it's done.")
            scan.apply_fix(scan.Finding("virus_scan", "Virus scan", fix="quick_scan"))
            return True
        if re.fullmatch(r"(?:clean|clear|delete|remove|empty)(?: up| out)?(?: (?:the|my|all))? (?:temp|temporary|junk|"
                        r"cache|cached|leftover)(?: files| folder| data)?", c):
            self.do_fix(scan.Finding("temp", "Temporary files", fix="clean_temp"))
            return True
        if re.fullmatch(r"(?:empty|clear|clean)(?: out)? (?:the |my )?(?:recycle bin|bin|trash|recycling bin)", c):
            self.do_fix(scan.Finding("recycle_bin", "Recycle Bin", fix="empty_bin"))
            return True
        if re.fullmatch(r"(?:switch to|turn on|set|use|change to|enable)(?: the)? (?:high|best|max|maximum) performance"
                        r"(?: mode| plan| power plan)?", c):
            self.do_fix(scan.Finding("power", "Power plan", fix="power_plan", target=scan.HIGH_PERFORMANCE))
            return True
        if re.search(r"\b(?:show|open|display)(?: me)?(?: the| my)? (?:scan |health |system )?(?:report|results)\b", c):
            if not self.scan_state.finished:
                self.say(f"There's no scan report yet, {n}. Say scan my laptop and I'll make one.")
            else:
                self.scan_state.show_report = True
                self.say(f"Here's the report, {n}.")
            return True
        if self._SCAN_ASK.search(c):
            self.start_scan()
            return True
        return False

    # --- looking after Claude while you're away
    _CLAUDE_ASK = re.compile(r"\b(?:look after|looks after|watch|keep an eye on|keep eye on|monitor|babysit|take care of"
                             r"|mind|handle|supervise|check on)\b.*\bclaude\b|\bclaude\b.*\b(?:i'll be right back|"
                             r"i will be right back|be right back|brb|while i'm away|while i am away)\b")
    _CLAUDE_STOP = re.compile(r"\b(?:stop|cancel|quit|end|no need to keep)\b.*\b(?:looking after|watching|minding|"
                              r"monitoring|babysitting|eye on)\b.*\bclaude\b|\bstop watching claude\b")

    def claude_command(self, c: str) -> bool:
        if self._CLAUDE_STOP.search(c):
            was = self.claude_minding
            self.claude_minding = False
            self.say(f"Done, {self.name}. I've stopped watching Claude." if was
                     else f"I wasn't watching Claude, {self.name}.")
            return True
        if self._CLAUDE_ASK.search(c):
            self.start_claude_minder()
            return True
        if self.claude_minding and re.fullmatch(r"(?:i'm|i am|im) back(?: now)?|i'm here|i am here", c):
            self.claude_minding = False
            self.say(f"Welcome back, {self.name}. Claude's window is all yours; I've stopped watching it.")
            return True
        return False

    def reply_topic(self) -> str:
        """Your private topic for answers from the phone. Only Jarvis reads it."""
        topic = str(self.s["phone_reply_topic"] or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", topic):
            topic = phone.new_topic()
            self.save_setting("phone_reply_topic", topic)
        return topic

    def start_claude_minder(self) -> None:
        n = self.name
        if self.claude_minding:
            self.say(f"I'm already watching Claude, {n}.")
            return
        wins = claude_watch.claude_windows()
        if not wins:
            self.say(f"I can't see Claude open right now, {n}. Open the Claude app or claude.ai, then say look after "
                     "my work on Claude, and I'll take it from there.")
            return
        hwnd = wins[0][0]
        topic = self.reply_topic() if self.phone.topic else ""
        self.claude_minding = True
        threading.Thread(target=self._mind_claude, args=(hwnd, topic), name="claude", daemon=True).start()
        if not self.phone.configured():
            how = (" Phone calls aren't set up yet, so I'll tell you out loud. Right-click my blue icon and choose "
                   "Set up phone calls to get a call instead.")
        elif topic:
            how = (" I'll call you, and send a picture of Claude to your phone. Tap Yes or Continue, or type a reply, "
                   "and I'll type it into Claude for you.")
        else:
            how = (" I'll call you. To answer Claude from your phone too, add the ntfy notification in Set up "
                   "phone calls.")
        self.say(f"Of course, {n}. I'm watching Claude. If it stops and waits for you while you're away, "
                 f"I'll let you know.{how} Keep the laptop unlocked; I'll keep the screen awake.")

    def _mind_claude(self, hwnd: int, topic: str) -> None:
        try:
            quiet = max(8.0, float(self.s["claude_quiet_seconds"] or 25))
            away = max(10.0, float(self.s["claude_away_seconds"] or 60))
        except (TypeError, ValueError):
            quiet, away = 25.0, 60.0
        minder = claude_watch.ClaudeMinder(quiet=quiet)
        since = str(int(time.time()))
        told = False
        prev = None
        claude_watch.keep_awake(True)
        log.info("watching Claude (window %s)", hwnd)
        try:
            while self.claude_minding and self.running:
                img = claude_watch.grab(hwnd) if hwnd else None
                if hwnd and img is None and not claude_watch.claude_windows():
                    self.pending.put(f"say:Claude's window has closed, {self.name}, so I've stopped watching it.")
                    break
                frac = claude_watch.changed_fraction(prev, img) if prev is not None else 0.0
                prev = img if img is not None else prev
                event = minder.step(frac)
                if event == "waiting":
                    if phone.idle_seconds() >= away:
                        self._tell_claude_waiting(img, topic)
                        told = True
                    else:
                        log.info("Claude has stopped; you're at the laptop, so no call")
                elif event == "working":
                    told = False
                if told and topic:
                    replies, since = phone.read_replies(topic, since)
                    if replies:
                        self._type_into_claude(hwnd, replies[-1], topic)
                        told = False
                        minder.state, minder.last_change = "working", time.monotonic()
                        continue
                if told and phone.idle_seconds() < 5:
                    told = False
                    self.pending.put(f"say:Welcome back, {self.name}. Claude is waiting for you.")
                time.sleep(4 if told else 2)
        except Exception:
            log.exception("watching Claude failed")
        finally:
            claude_watch.keep_awake(False)
            self.claude_minding = False
            log.info("stopped watching Claude")

    def _tell_claude_waiting(self, img, topic: str) -> None:
        said = "Claude has stopped. It has finished, or it is waiting for your answer."
        log.info("Claude is waiting; telling your phone")
        if not self.phone.configured():
            self.pending.put(f"say:{self.name.capitalize()}, {said[0].lower() + said[1:]}")
            return
        if self.phone.topic:
            ok, how = self.phone.notify_with_picture(
                "Claude is waiting for you",
                "Claude has stopped. Tap Yes or Continue, or Type a reply, and Jarvis types it into Claude.",
                claude_watch.png_bytes(img), reply_topic=topic, buttons=["Yes", "Continue"])
            log.info("Claude picture to your phone: %s", how)
        if self.phone.telegram_user:
            extra = " I've sent a picture of it to your phone. Reply there and I'll type it into Claude." \
                if self.phone.topic else ""
            ok, how = self.phone.call(self._call_text(said + extra))
            log.info("Claude call: %s", how)

    def _type_into_claude(self, hwnd: int, text: str, topic: str) -> None:
        text = claude_watch.clean_reply(text)
        if not text:
            return
        log.info("typing your phone reply into Claude (%d characters)", len(text))
        if hwnd:
            claude_watch.show_window(hwnd)
        time.sleep(0.8)
        control.type_text(text)
        time.sleep(0.2)
        control.press("enter")
        if self.phone.topic and hwnd:
            time.sleep(4)
            self.phone.notify_with_picture("Typed into Claude", f"Jarvis typed: {text[:200]}",
                                           claude_watch.png_bytes(claude_watch.grab(hwnd)))

    # --- phone alerts: ring your phone when a long job is done
    SETUP_PHONE = ("Phone calls aren't set up yet, {n}. Right-click my blue icon near the clock and choose "
                   "Set up phone calls. It takes a minute.")

    _EXPORT_ASK = re.compile(r"\b(call|ring|phone|tell|let me know|notify|alert|inform|wake)\b.*"
                             r"\b(export|exporting|exports|render|rendering|renders)\b")
    _APP_ASK = re.compile(r"^(?:call|ring|phone|tell|notify|alert|inform)(?: me)?(?: up)? (?:when|once|after|as soon as) "
                          r"(?:the |my )?(.+?)(?: is| has| gets)?(?: done| finished| finishes| completes| complete"
                          r"| over| ends| stops| ready)(?: with .+)?$")
    _TIMER_ASK = re.compile(r"^(?:call|ring) (?:me|my phone) (?:in|after) (.+?) (minutes?|mins?|hours?|hrs?)"
                            r"(?: (?:to|about|and remind me to|and remind me about|and tell me to|and say) (.+))?$")

    def phone_command(self, c: str) -> bool:
        n = self.name
        if re.fullmatch(r"(?:test|try)(?: out)?(?: the| my)? (?:phone call|phone alert|phone|call)s?"
                        r"|call (?:me|my phone) now|ring my phone|call my phone", c):
            if not self.phone.configured():
                self.say(self.SETUP_PHONE.format(n=n))
                return True
            self.say(f"Calling your phone now, {n}.")
            threading.Thread(target=self._send_alert, daemon=True,
                             args=("This is a test from Jarvis. Phone alerts are working.", True)).start()
            return True
        if re.search(r"\b(stop watching|cancel (?:the |my |that )?(?:phone )?(?:call|calls|alert|alerts|reminder)|"
                     r"don't call me|do not call me|no need to call)\b", c):
            self.export_armed, self.app_watches, self.call_timers = None, [], []
            self.say(f"Done, {n}. I won't call you about it.")
            return True
        m = self._TIMER_ASK.match(c)
        if m:
            spoken = m.group(1).strip()
            try:
                amount = 1.0 if spoken in ("a", "an", "one") else float(answers.words_to_numbers(spoken).strip())
            except ValueError:
                amount = 0
            if amount <= 0:
                return False
            minutes = amount * (60 if m.group(2).startswith("h") else 1)
            about = (m.group(3) or "").strip()
            msg = f"You asked me to call you{' to ' + about if about else ''}."
            self.call_timers.append((time.monotonic() + minutes * 60, msg))
            when = f"{int(amount) if amount == int(amount) else amount} {m.group(2)}"
            extra = "" if self.phone.configured() else " " + self.SETUP_PHONE.format(n=n)
            self.say(f"Will do, {n}. I'll call your phone in {when}.{extra}")
            return True
        wants_call = bool(re.search(r"\b(call|ring|phone)\b", c))
        if self._EXPORT_ASK.search(c) and re.search(r"\b(when|once|after|as soon as|done|finish|finished|complete)\b", c):
            self.export_armed = {"call": wants_call}
            busy = self.export_watcher.tracker.busy() if self.export_watcher else []
            seen = f" I can see {watch.nice_name(busy[0])} exporting." if busy else ""
            how = "call your phone" if wants_call else "tell you, and call your phone if you're away,"
            line = f"Will do, {n}.{seen} I'll {how} the moment the export finishes."
            if not self.phone.configured():
                line = (f"Will do, {n}.{seen} I'll tell you out loud when the export finishes. "
                        + self.SETUP_PHONE.format(n=n))
            self.say(line)
            return True
        m = self._APP_ASK.match(c)
        if m:
            what = re.sub(r"^(?:the|my)\s+", "", m.group(1)).strip()
            if re.search(r"\bclaude\b", what):
                self.start_claude_minder()
                return True
            if re.search(r"\b(chatgpt|chat gpt|gemini|ai|task)\b", what):
                self.say(f"I can watch Claude's window for you, {n}: say look after my work on Claude. For ChatGPT "
                         "and Gemini, their phone apps notify you the moment a reply is ready.")
                return True
            word = re.sub(r"\b(app|application|program|software)\b", "", what).strip()
            word = {"premiere": "premiere", "premiere pro": "premiere", "media encoder": "media encoder",
                    "after effects": "afterfx", "capcut": "capcut", "cap cut": "capcut",
                    "davinci": "resolve", "davinci resolve": "resolve"}.get(word, word)
            w = watch.AppWatcher(word)
            try:
                running = bool(w.find())
            except Exception:
                running = False
            if not running:
                if not wants_call:
                    return False                 # probably a question, like "tell me when Diwali is over"
                self.say(f"I can't see {what} running right now, {n}.")
                return True
            self.app_watches.append((w, wants_call, what))
            how = "call your phone" if wants_call else "tell you"
            extra = "" if self.phone.configured() or not wants_call else " " + self.SETUP_PHONE.format(n=n)
            self.say(f"Will do, {n}. I'll {how} when {what} has finished working.{extra}")
            return True
        return False

    def _call_text(self, message: str) -> str:
        return f"{phone.part_of_day()}, {self.name}. This is Jarvis. {message}"

    def _send_alert(self, message: str, test: bool = False) -> None:
        done = self.phone.alert(self._call_text(message))
        log.info("phone alert: %s", ", ".join(done) or "failed")
        if not test:
            return
        n = self.name
        problem = getattr(self.phone, "last_problem", "")
        reply = getattr(self.phone, "last_reply", "")
        if "call" in done:
            heard = f" CallMeBot said: {reply[:160]}" if reply else ""
            self.pending.put(f"say:CallMeBot has taken the call, {n}. Your phone should ring within a minute.{heard}")
        elif self.phone.telegram_user:
            fix = phone.CALL_FIXES.get(problem, phone.CALL_FIXES["error"])
            heard = f" Its exact words were: {reply[:160]}." if reply else ""
            also = " The notification did go through." if "notification" in done else ""
            self.pending.put(f"say:The call didn't go through, {n}. {fix}{heard}{also}")
        elif not done:
            self.pending.put(f"say:I couldn't reach your phone, {n}. Check that the laptop is online.")

    def job_done(self, message: str, force_call: bool = False) -> None:
        """Says it on the laptop; rings the phone if you asked, or if you're away and don't react."""
        self.pending.put(f"say:{self.name.capitalize()}, {message[0].lower() + message[1:]}")
        if not self.phone.configured():
            return

        def decide() -> None:
            if force_call:
                self._send_alert(message)
                return
            try:
                away = float(self.s["call_when_away_minutes"] or 2) * 60
            except (TypeError, ValueError):
                away = 120.0
            start = time.monotonic()
            if phone.idle_seconds() >= away:
                self._send_alert(message)
                return
            while time.monotonic() - start < away:
                time.sleep(self.away_poll)
                if phone.idle_seconds() <= time.monotonic() - start:
                    return                       # you touched the laptop: you've seen it
            self._send_alert(message)

        threading.Thread(target=decide, daemon=True).start()

    def on_export_done(self, path: str) -> None:
        armed = self.export_armed
        if armed is None:
            if not self.s["watch_exports"] or time.monotonic() - self.editors_seen > 600:
                return                           # not asked, and no editing app open: not an export
        self.export_armed = None
        self.job_done(f"Your export, {watch.nice_name(path)}, is complete.", force_call=bool(armed and armed["call"]))

    def export_folders(self) -> list[Path]:
        home = Path.home()
        folders = [home / "Videos", home / "Desktop", home / "Documents", home / "Music"]
        folders += [home / "OneDrive" / x for x in ("Videos", "Desktop", "Documents")]
        extra = self.s["export_folders"] or []
        if isinstance(extra, str):
            extra = [extra]
        folders += [Path(os.path.expandvars(os.path.expanduser(str(x)))) for x in extra]
        return [f for f in folders if f.is_dir()]

    def watch_step(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self.s["watch_exports"] or self.export_armed is not None:
            if self.export_watcher is None:
                self.export_watcher = watch.ExportWatcher(self.export_folders(), self.on_export_done)
            self.export_watcher.poll(now)
            if self.export_watcher.editors_open:
                self.editors_seen = now
        for item in list(self.app_watches):
            w, wants_call, what = item
            if w.step(w.cpu(), now):
                self.app_watches.remove(item)
                self.job_done(f"{what[0].upper() + what[1:]} has finished.", force_call=wants_call)
        for item in list(self.call_timers):
            due, msg = item
            if now >= due:
                self.call_timers.remove(item)
                self.pending.put(f"say:{msg}")
                if self.phone.configured():
                    threading.Thread(target=self._send_alert, args=(msg,), daemon=True).start()

    def watch_loop(self) -> None:
        while self.running:
            try:
                self.watch_step()
            except Exception:
                log.exception("watching for finished jobs failed")
            time.sleep(5)

    def whatsapp_request(self, c: str):
        """(contact, message or None) if this is a WhatsApp message request."""
        m = self._WA_TO.match(c)
        if not m:
            m = self._WA_SHORT.match(c)
            if not m or len(m.group(1).split()) > 3 or re.match(r"(me|us|him|her|them|it)\b", m.group(1)):
                return None
        contact = re.sub(r"^(?:my |the )", "", m.group(1)).strip()
        return contact, (m.group(2) or None)

    def whatsapp_message(self, contact: str, message: str | None = None) -> None:
        n = self.name
        book = self.s["whatsapp_contacts"] or {}
        key = best_name_match(contact, list(book)) if isinstance(book, dict) and book else None
        exact = str(book[key]) if key else contact.title()
        found = INSTALLED.find("WhatsApp")
        if not found:
            self.say(f"To send WhatsApp messages I need the WhatsApp app on this laptop, {n}. "
                     "Get it free from the Microsoft Store, sign in once, then ask me again.")
            return
        self.say(random.choice([f"Opening WhatsApp, {n}.", f"Right away, {n}. Opening WhatsApp."]))
        if not control.find_window("WhatsApp"):
            INSTALLED.launch(found[1])
        if not control.bring_to_front("WhatsApp", wait=15):
            self.say(f"WhatsApp didn't come to the front, {n}. Please click on it once and ask me again.")
            return
        control.press("ctrl", "f")                           # WhatsApp's search box
        time.sleep(0.4)
        control.press("ctrl", "a")
        control.type_text(exact)
        time.sleep(1.6)
        keys = str(self.s["whatsapp_open_chat_keys"] or "down enter").split()
        for k in keys:
            if k in control.VK:
                control.press(k)
                time.sleep(0.35)
        time.sleep(0.8)
        if not control.in_front("WhatsApp"):
            self.say(f"Something else came to the front, {n}, so I stopped before typing anything.")
            return
        if not message:
            message = self.ask_and_listen(f"I've opened the chat with {exact}. What message do you want me to send, {n}?",
                                          timeout=10, pause=1.3)
        if not message:
            self.say(f"I didn't catch the message, {n}. Nothing was typed or sent.")
            return
        message = message.strip()
        message = message[:1].upper() + message[1:]
        if not control.in_front("WhatsApp"):
            self.say(f"WhatsApp isn't in front any more, {n}, so I stopped before typing.")
            return
        control.type_text(message)
        if self.ask_yes_no(f"I've typed: {message}. Shall I send it to {exact}, {n}? Please check the chat name "
                           "on the screen, then say yes to send."):
            if not control.in_front("WhatsApp"):
                self.say(f"WhatsApp isn't in front any more, {n}, so I didn't send it.")
                return
            control.press("enter")
            self.say(random.choice([f"Sent, {n}.", f"Message sent to {exact}, {n}."]))
        else:
            self.say(f"Alright, {n}. I haven't sent it. The message is still typed in the chat if you want to "
                     "change it.")

    def weather(self, question: str) -> None:
        n = self.name
        city = answers.weather_city(question)
        if not city:
            city = (self.s["your_city"] or "").strip()
        if not city:
            heard = self.ask_and_listen(f"Which city are you in, {n}?")
            heard = re.sub(r"^(?:i am in|i'm in|i live in|in|it's|it is|my city is)\s+", "", heard).strip()
            heard = re.sub(r"\b(sir|jarvis|please)\b", "", heard).strip()
            if not heard:
                self.say(f"I didn't catch the city, {n}. Say my city is, and then your city.")
                return
            city = heard.title()
            self.save_setting("your_city", city)
        when = "tomorrow" if "tomorrow" in question else "today"

        def job():
            try:
                report = answers.get_weather(city, when)
            except Exception:
                log.exception("weather lookup failed")
                return f"I can't reach the weather service right now, {n}. The internet may be down."
            if report:
                return report
            if answers.weather_city(question) and self.brain.available():
                return self.answer_question(question)       # "temperature of the sun" is not a city
            return f"I couldn't find a place called {city}, {n}. Say my city is, and then your city."

        self.think(question, job)

    def remember_asked(self, text: str) -> None:
        if self.memory and self.s["remember_last_session"]:
            self.memory.asked(text)

    def close_app(self, what: str) -> None:
        apps = self.s["apps"] or {}
        key = best_name_match(what, list(apps), loose=True)
        exe = None
        exes = [t.strip() for t in str(apps[key]).split("|") if t.strip().lower().endswith(".exe")] if key else []
        if exes:
            exe = Path(exes[0]).name
        elif key == "spotify" or normalize(what) == "spotify":
            exe = "Spotify.exe"
        elif re.fullmatch(r"[a-z0-9 ]+", normalize(what)):
            exe = normalize(what).replace(" ", "") + ".exe"
        if not exe or not IS_WINDOWS:
            self.say(f"I'm not sure how to close {what}, {self.name}.")
            return
        result = subprocess.run(["taskkill", "/IM", exe], capture_output=True, creationflags=0x08000000)
        if result.returncode == 0:
            self.say(f"Closed {key or what}.")
        else:
            self.say(f"{(key or what).capitalize()} doesn't seem to be open, {self.name}.")

    def battery_report(self) -> str:
        try:
            import psutil

            b = psutil.sensors_battery()
        except Exception:
            b = None
        if b is None:
            return f"I can't read the battery on this machine, {self.name}."
        plugged = "and charging" if b.power_plugged else "on battery power"
        return f"Battery is at {int(b.percent)} percent, {plugged}."

    def take_screenshot(self) -> None:
        try:
            from PIL import ImageGrab

            folder = Path.home() / "Pictures" / "Jarvis screenshots"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / _dt.datetime.now().strftime("screenshot %Y-%m-%d %H-%M-%S.png")
            ImageGrab.grab(all_screens=True).save(path)
            self.say(f"Screenshot saved in your Pictures folder, {self.name}.")
        except Exception as exc:
            log.warning("screenshot failed: %s", exc)
            self.say(f"I couldn't take a screenshot, {self.name}.")

    def check_key_file(self) -> None:
        try:
            key = read_key_file()
        except Exception:
            log.exception("Couldn't read the key file")
            return
        if not key:
            return
        brand, _ = save_key(key)
        self.s.reload()
        ok, message = test_ai_key(key, self.s)
        log.info("Key from the key file saved for %s; test passed: %s", brand, ok)
        self.say(f"Got your {brand} key, {self.name}. " + (f"It works. Jarvis will use {brand}." if ok else message))

    def settings_mistake_message(self) -> str:
        line = re.match(r"line (\d+)", self.s.error or "")
        where = f"on line {line.group(1)} of my settings" if line else "in my settings file"
        msg = f"{self.name.capitalize()}, there's a typing mistake {where}, so I'm using my normal settings."
        if self.s.salvaged_key:
            msg += " I did find your key, so I can still answer questions."
        else:
            msg += " The easiest way to add a key is 'Jarvis AI key' on your desktop."
        return msg

    # --- main loop
    def apply_listening_speed(self) -> None:
        if self.ears is not None and hasattr(self.ears, "quick_end"):
            try:
                self.ears.quick_end = max(0.3, min(2.0, float(self.s["end_of_speech_pause"])))
            except (TypeError, ValueError):
                self.ears.quick_end = 1.0

    def everyday_lines(self) -> list[str]:
        lines = ["Mm hmm.", "Okay.", "Done.", "Typed.", "Opening Spotify."]
        for n in self.all_names():
            lines += [a.format(n=n) for a in self.ACKS] + [
                f"Yes, {n}?", f"I'm listening, {n}.", f"Done, {n}.", f"Opening WhatsApp, {n}.",
                f"What can I do for you, {n}?", f"How can I help, {n}?", f"My pleasure, {n}.",
                f"Very good, {n}. I'll be here when you need me.", f"I'm right here, {n}."]
        return list(dict.fromkeys(lines))

    def prewarm_song(self) -> None:
        """Make the song's words ahead of time, so the first 'daddy is home' is instant."""
        try:
            import sing

            line = str(self.s["song_words"] or "")
            for word, (semi, beats) in zip(sing.words_of(line), sing.tune_for(len(sing.words_of(line)))):
                self.voice.synth(word, rate=sing.speed_for(beats), pitch=sing.pitch_for(semi))
        except Exception:
            pass

    def prewarm_boot_sound(self) -> None:
        """Make the start-up sound ahead of time, so the show starts the moment you call him."""
        try:
            if self.s["boot_animation"] and self.s["boot_sound"]:
                import boot

                boot.boot_sound(max(2.0, min(12.0, float(self.s["boot_seconds"] or 7))))
        except Exception:
            pass

    def run(self) -> None:
        threading.Thread(target=self.prewarm_boot_sound, daemon=True).start()
        if hasattr(self.voice, "prewarm"):
            def warm():
                self.voice.prewarm(self.everyday_lines())
                self.prewarm_song()
            threading.Thread(target=warm, daemon=True).start()
        if self.s["speak_when_windows_starts"]:
            self.say(f"Jarvis online, {self.name}. Say the words when you're home.")
        if self.s.error:
            self.say(self.settings_mistake_message())
        log.info("Jarvis is asleep; waiting for the wake phrase")
        self.apply_listening_speed()
        self.apply_hearing_settings()
        threading.Thread(target=self.watch_loop, name="watcher", daemon=True).start()
        while self.running:
            if self.s.reload():
                log.info("settings reloaded")
                self.apply_listening_speed()
                self.apply_hearing_settings()
                if self.s.error:
                    self.say(self.settings_mistake_message())
            try:
                event = self.pending.get_nowait()
            except queue.Empty:
                event = None
            if event == "talk":
                self.wake()
                self.say(f"Yes, {self.name}?")
                self.last_activity = time.monotonic()
            elif event == "routine":
                self.wake()
                self.home_routine()
                self.last_activity = time.monotonic()
            elif event == "enroll":
                self.wake()
                self.enroll_voice()
            elif event == "sleep":
                if self.active:
                    self.go_to_sleep()
            elif event == "quit":
                break
            elif event == "scan":
                self.wake()
                self.start_scan()
                self.last_activity = time.monotonic()
            elif event == "scan_done":
                self.report_scan()
                self.last_activity = time.monotonic()
            elif event == "apps":
                self.wake()
                self.refresh_apps()
                self.last_activity = time.monotonic()
            elif event == "claude":
                self.wake()
                self.start_claude_minder()
                self.last_activity = time.monotonic()
            elif event == "fix_hearing":
                self.wake()
                self.repair_hearing()
                self.last_activity = time.monotonic()
            elif event and event.startswith("say:"):
                self.say(event[4:])

            if time.monotonic() - self.last_key_check > 3:
                self.last_key_check = time.monotonic()
                self.check_key_file()

            if self.memory and self.s["remember_last_session"] and time.monotonic() - self.last_snapshot > 60:
                self.last_snapshot = time.monotonic()
                self.memory.snapshot()

            if self.active and time.monotonic() - self.last_activity > self.sleep_after():
                self.go_to_sleep()

            if self.ears and hasattr(self.ears, "health"):
                self.ears.health()                         # V17: reopen the microphone if it stopped
            if self.pending_heard:                         # said while Jarvis was busy: next in line
                heard = self.pending_heard.pop(0)
            else:
                heard = self.ears.listen(timeout=0.5) if self.ears else None
            if heard:
                try:
                    self.on_heard(heard)
                except Exception:
                    log.exception("Command failed")
                    self.say(f"Something went wrong there, {self.name}.")
                    if self.orb and self.active:
                        self.orb.set_mode("listening")
            elif not self.ears:
                time.sleep(0.5)
        self.running = False


# ------------------------------------------------------------- tray icon ----
def run_qt(jarvis: "Jarvis", worker: threading.Thread, orb_state, settings: Settings) -> None:
    """Shows the orb and the tray icon. Runs on the main thread until Jarvis stops."""
    from PySide6.QtCore import QPointF, Qt, QTimer
    from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPen, QPixmap, QRadialGradient
    from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    orb_window = None
    if settings["show_orb"] and orb_state is not None:
        from orb import OrbWindow

        try:
            size = int(settings["orb_size"] or 460)
        except (TypeError, ValueError):
            size = 460
        orb_window = OrbWindow(orb_state, max(200, min(900, size)), str(settings["orb_position"] or "center"),
                               str(settings["orb_style"] or "galaxy"))
    boot_window = None
    if orb_state is not None and getattr(orb_state, "boot", None) is not None:
        try:
            from boot import make_window

            boot_window = make_window(orb_state.boot, orb_window)
        except Exception:
            log.exception("The start-up animation can't run; the orb still works")
    scan_windows = ()
    if orb_state is not None and getattr(orb_state, "scan", None) is not None:
        try:
            from scan import make_windows

            scan_windows = make_windows(orb_state.scan)
        except Exception:
            log.exception("The scan animation can't run; the scan still works")

    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    g = QRadialGradient(QPointF(28, 26), 30)
    g.setColorAt(0.0, QColor(210, 245, 255))
    g.setColorAt(0.35, QColor(70, 190, 255))
    g.setColorAt(1.0, QColor(10, 40, 110))
    p.setBrush(g)
    p.setPen(QPen(QColor(120, 220, 255), 3))
    p.drawEllipse(5, 5, 54, 54)
    p.end()

    tray = QSystemTrayIcon(QIcon(pix))
    tray.setToolTip("Jarvis: say \"Hey Jarvis!\"")
    menu = QMenu()
    title = QAction("Jarvis is listening for the wake phrase", menu)
    title.setEnabled(False)
    menu.addAction(title)
    menu.addSeparator()
    actions = [
        ("Talk to Jarvis", lambda: jarvis.pending.put("talk")),
        ("Greet me", lambda: jarvis.pending.put("routine")),
        ("Send Jarvis to sleep", lambda: jarvis.pending.put("sleep")),
        ("Scan my laptop", lambda: jarvis.pending.put("scan")),
        ("Show the scan report", lambda: setattr(jarvis.scan_state, "show_report", True)),
        ("Look after Claude while I'm away", lambda: jarvis.pending.put("claude")),
        ("Find all my apps again", lambda: jarvis.pending.put("apps")),
        ("Teach Jarvis my voice", lambda: jarvis.pending.put("enroll")),
        ("Fix Jarvis's hearing", lambda: jarvis.pending.put("fix_hearing")),
        ("Paste AI key...", lambda: subprocess.Popen([sys.executable, str(CODE_DIR / "set_key.py")])),
        ("Set up phone calls...", lambda: subprocess.Popen([sys.executable, str(CODE_DIR / "phone_setup.py")])),
        ("Open the key text file", lambda: (ensure_key_file(), subprocess.Popen(["notepad.exe", str(KEY_FILE)]))),
        ("Settings", lambda: subprocess.Popen(["notepad.exe", str(SETTINGS_FILE)])),
        ("What Jarvis heard (log)", lambda: subprocess.Popen(["notepad.exe", str(LOG_FILE)])),
    ]
    keep = []
    for label, fn in actions:
        a = QAction(label, menu)
        a.triggered.connect(fn)
        menu.addAction(a)
        keep.append(a)
    menu.addSeparator()

    def quit_app():
        jarvis.pending.put("quit")
        jarvis.running = False
        app.quit()

    q = QAction("Quit Jarvis", menu)
    q.triggered.connect(quit_app)
    menu.addAction(q)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: jarvis.pending.put("talk")
                           if reason == QSystemTrayIcon.DoubleClick else None)
    tray.show()

    watcher = QTimer()
    watcher.timeout.connect(lambda: None if worker.is_alive() else app.quit())
    watcher.start(500)
    app.exec()
    if orb_window is not None:
        orb_window.close()
    if boot_window is not None:
        boot_window.close()
    for w in scan_windows:
        w.close()
    tray.hide()


# ------------------------------------------------------------ single run ----
def already_running() -> bool:
    try:
        pid = int(PID_FILE.read_text().strip())
    except Exception:
        return False
    if pid == os.getpid():
        return False
    try:
        import psutil

        if psutil.pid_exists(pid):
            name = psutil.Process(pid).name().lower()
            return "python" in name
    except Exception:
        pass
    return False


def show_message(title: str, text: str) -> None:
    log.error("%s: %s", title, text)
    if IS_WINDOWS:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)
    else:
        print(f"{title}: {text}")


def whisper_status() -> dict:
    """What the last Whisper install found: {"ok", "model", "reason", "checked"}, or {} if none."""
    try:
        data = json.loads(WHISPER_STATUS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def run_whisper_install() -> tuple[bool, str]:
    """Run the installer's sharper-hearing step in the background (pip + model + a test run).
    Returns (worked, reason)."""
    exe = Path(sys.executable)
    console = exe.with_name("python.exe")
    if exe.name.lower() == "pythonw.exe" and console.exists():
        exe = console
    flags = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)} if sys.platform == "win32" else {}
    try:
        r = subprocess.run([str(exe), str(CODE_DIR / "setup_helper.py"), "whisper"], capture_output=True,
                           text=True, timeout=7200, **flags)
        for line in (r.stdout or "").splitlines():
            if line.strip():
                log.info("hearing install: %s", line.strip())
    except Exception as exc:
        log.exception("couldn't run the hearing install")
        return False, str(exc)
    status = whisper_status()
    return bool(status.get("ok")) and r.returncode == 0, str(status.get("reason") or "")


def setup_whisper(ears, settings) -> None:
    """V17: after 'Hey Jarvis', the whole sentence is heard again by Whisper, which is far more
    accurate than the small Vosk model. Without the Whisper files, Jarvis uses Vosk as before."""
    def opt(name, default):
        try:
            value = settings[name]
        except KeyError:
            return default
        return default if value in (None, "") else value

    if str(opt("speech_engine", "whisper")).strip().lower() == "vosk":
        log.info("Hearing: Vosk only (speech_engine is set to vosk)")
        ears.hearing_note = "chosen"
        return
    hints = ", ".join(["Jarvis", str(opt("call_me", "sir")), "Spotify", "WhatsApp", "YouTube", "Chrome",
                       "Premiere Pro", "Telegram", "Claude"])
    import importlib

    importlib.invalidate_caches()                       # it may have been installed a moment ago
    status = whisper_status()
    size = str(opt("whisper_model", "small"))
    if status.get("ok") and status.get("model") and not (MODELS_DIR / f"whisper-{size}" / "model.bin").exists():
        size = str(status["model"])                    # the installer fell back to a smaller model
    whisper = hearing.WhisperEars(MODELS_DIR, size, str(opt("speech_language", "en")), hints)
    if status and not status.get("ok") and whisper.installed():
        # the installer's test run failed on this laptop: don't risk it inside Jarvis
        log.warning("Hearing: BASIC (Vosk). Whisper didn't pass its test run: %s", status.get("reason"))
        ears.hearing_note = "failed"
        return
    if not whisper.installed():
        log.warning("Hearing: BASIC (Vosk). Whisper %s; run 'Install Jarvis' again to add it.",
                    whisper.why_missing())
        ears.hearing_note = "missing"
        return
    ears.whisper = whisper
    ears.hearing_note = None
    log.info("Hearing: SHARP (Whisper %s), loading in the background", whisper.model_name)

    def load():
        if not whisper.load():
            ears.hearing_note = "failed"
            log.warning("Hearing: Whisper couldn't start; using Vosk")
    threading.Thread(target=load, name="whisper-load", daemon=True).start()


def main() -> int:
    setup_logging()
    if already_running():
        log.info("Jarvis is already running.")
        return 0
    PID_FILE.write_text(str(os.getpid()))
    log.info("Jarvis %s starting (code in %s)", JARVIS_VERSION, CODE_DIR)

    settings = Settings()
    model_dir = MODELS_DIR / settings["speech_model"]
    if not model_dir.exists():
        PID_FILE.unlink(missing_ok=True)
        show_message("Jarvis", "Jarvis's speech files are missing. Please run 'Install Jarvis' again.")
        return 1
    try:
        device = None
        try:
            wanted_mic = settings["microphone"]
        except KeyError:
            wanted_mic = ""
        if wanted_mic:
            device = find_input_device(wanted_mic)
            if device is None:
                log.warning("Microphone %r from the settings wasn't found; using Windows' default", wanted_mic)
        ears = Ears(model_dir, MODELS_DIR / SPEAKER_MODEL, mic_boost=settings["mic_boost"], device=device)
    except Exception as exc:
        PID_FILE.unlink(missing_ok=True)
        show_message("Jarvis", "Jarvis can't hear you: no microphone was found, or Windows is blocking it.\n\n"
                               "Open Settings > Privacy & security > Microphone and turn on "
                               "'Let desktop apps access your microphone', then start Jarvis again.\n\n"
                               f"Details: {exc}")
        return 1

    setup_whisper(ears, settings)

    use_qt = "--no-tray" not in sys.argv
    orb_state = None
    if use_qt:
        try:
            sys.path.insert(0, str(CODE_DIR))
            from boot import BootState
            from orb import OrbState

            orb_state = OrbState()
            orb_state.boot = BootState()
            orb_state.scan = scan.ScanState()
        except Exception:
            log.exception("The orb and tray icon can't start; running without them")
            use_qt = False

    voice = Voice(settings, ears, orb_state)
    ensure_key_file()
    memory = SessionMemory(SESSION_FILE, PREVIOUS_SESSION_FILE)
    jarvis = Jarvis(settings, ears, voice, Brain(settings), orb_state, VoicePrint(VOICEPRINT_FILE), memory)
    def apps_at_start():
        INSTALLED.refresh()
        try:
            sync_app_list(settings)
        except Exception:
            log.exception("Couldn't update the apps list")
    threading.Thread(target=apps_at_start, daemon=True).start()

    worker = threading.Thread(target=jarvis.run, name="jarvis", daemon=True)
    worker.start()
    try:
        if use_qt:
            try:
                run_qt(jarvis, worker, orb_state, settings)
            except Exception:
                log.exception("Tray icon failed; Jarvis keeps listening without it")
                worker.join()
        else:
            worker.join()
    except KeyboardInterrupt:
        pass
    finally:
        jarvis.running = False
        ears.close()
        try:
            PID_FILE.unlink()
        except OSError:
            pass
        log.info("Jarvis stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
