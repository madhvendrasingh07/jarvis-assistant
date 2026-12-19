"""Phone alerts: Jarvis rings your phone when something you were waiting for is done.

Two free routes, both go only to your own phone:
  * a Telegram voice call through CallMeBot (free for personal use). Your phone rings like a
    call and a voice reads the message. Needs Telegram on the phone, and one-time /start to
    @CallMeBot_txtbot in Telegram.
  * an ntfy push notification (free, no account): a loud, urgent notification in the ntfy app.

Nothing here ever calls anyone but you.
"""
from __future__ import annotations

import datetime as _dt
import html as _html
import json
import logging
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("jarvis")

CALLMEBOT_URL = "https://api.callmebot.com/start.php"
NTFY_URL = "https://ntfy.sh/"
UA = "JarvisHomeAssistant/1.0 (personal voice assistant for Windows)"


def http_get(url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = 25,
             method: str | None = None) -> tuple[int, str]:
    """(status, body). Tests replace this."""
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})},
                                 method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(64000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(4000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body


def reply_text(body: str) -> str:
    """CallMeBot answers with a small web page: just its words, on one line."""
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", body or "")
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = _html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()[:400]


# What CallMeBot says when the call can't happen. Its page answers "200 OK" even then, which is why
# Jarvis used to say "it will call you shortly" while no call ever came.
_CALL_PROBLEMS = [
    ("not allowed yet", r"not (?:yet )?authori[sz]ed|need to authori[sz]e|please authori[sz]e|authori[sz]e callmebot"
                        r"|/start|not allowed to call|permission"),
    ("privacy", r"privacy|security settings|calls? (?:are |is )?disabled|disabled calls|does not accept calls"
                r"|doesn'?t accept calls|can'?t be called|cannot be called"),
    ("unknown user", r"(?:user(?:name)?|account) (?:not found|does not exist|doesn'?t exist|unknown|invalid)"
                     r"|(?:invalid|unknown|wrong) (?:user|username|telegram)|no such user|not a valid|\bnot found\b"),
    ("busy", r"too many|rate limit|limit reached|quota|try (?:again )?later|please wait|wait \d+|slow down"
             r"|queue is full|busy"),
    ("blocked", r"\bblocked\b|\bbanned\b|\bspam\b"),
    ("error", r"\berror\b|\bfailed\b|\bfailure\b|\bproblem\b|\bexception\b|missing|not sent"),
]

# What Jarvis says for each problem, and how to fix it on the phone.
CALL_FIXES = {
    "not allowed yet": "CallMeBot hasn't been given permission to call you. Sending /start to the bot is often "
                       "not enough for calls. Right-click my icon, choose Set up phone calls, click Allow on the "
                       "web, sign in with Telegram on that page and allow CallMeBot, then wait two minutes and "
                       "test once.",
    "privacy": "Telegram is blocking the call. On your phone: Telegram > Settings > Privacy and Security > Calls, "
               "set 'Who can call me' to Everybody (or add CallMeBot under Always allow), then try again.",
    "unknown user": "CallMeBot can't find that Telegram name. On your phone: Telegram > Settings shows your "
                    "username (it starts with @). If you have none, tap Username and make one, then type it in "
                    "Set up phone calls.",
    "busy": "CallMeBot says it was asked too often. Wait ten minutes, then test once. I'll hold off by myself "
            "until then.",
    "blocked": "CallMeBot has blocked calls to this account. Send /start to @CallMeBot_txtbot again, "
               "and if that doesn't help, use the ntfy notification instead.",
    "error": "CallMeBot said there was a problem.",
    "no internet": "The laptop couldn't reach CallMeBot. Check the internet and try again.",
}


# CallMeBot's free service blocks anyone who calls it too often, and stays cross for a while. So Jarvis
# (and the setup window) leave at least CALL_GAP seconds between calls, and wait BUSY_PAUSE after a
# "too many requests". The time is kept in a small file both share.
CALL_GAP = 75.0
BUSY_PAUSE = 600.0
COOLDOWN_FILE = Path(tempfile.gettempdir()) / "jarvis_callmebot_wait.json"


def call_wait_left(now: float | None = None) -> float:
    """Seconds to wait before CallMeBot may be called again (0 = go ahead)."""
    now = time.time() if now is None else now
    try:
        data = json.loads(COOLDOWN_FILE.read_text())
        return max(0.0, float(data.get("next", 0)) - now)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def _note_call(busy: bool, now: float | None = None) -> None:
    now = time.time() if now is None else now
    try:
        COOLDOWN_FILE.write_text(json.dumps({"next": now + (BUSY_PAUSE if busy else CALL_GAP)}))
    except OSError:
        pass


def auth_link(body: str) -> str:
    """The 'click here to authorize' link in CallMeBot's reply, if it is on CallMeBot's own site."""
    for href in re.findall(r"""href\s*=\s*["']([^"']+)["']""", body or "", re.I):
        href = _html.unescape(href).strip()
        u = urllib.parse.urlparse(href)
        host = (u.hostname or "").lower()
        if u.scheme == "https" and (host == "callmebot.com" or host.endswith(".callmebot.com")) \
                and re.search(r"auth|login|allow|start", href, re.I):
            return href
    return ""


def call_problem(status: int, body: str) -> str:
    """'' when CallMeBot took the call, otherwise the kind of problem."""
    text = reply_text(body).lower()
    for kind, pattern in _CALL_PROBLEMS:
        if re.search(pattern, text):
            return kind
    if status >= 400:
        return "error"
    return ""


def part_of_day(now: _dt.datetime | None = None) -> str:
    h = (now or _dt.datetime.now()).hour
    if 5 <= h < 12:
        return "Good morning"
    if 12 <= h < 17:
        return "Good afternoon"
    return "Good evening"


def clean_username(text: str) -> str:
    """'@your_name', 't.me/your_name', '+91 98765 43210' -> a form CallMeBot accepts ('' if unusable)."""
    t = (text or "").strip()
    t = re.sub(r"^(?:https?://)?(?:www\.)?t(?:elegram)?\.me/", "", t, flags=re.I)
    digits = re.sub(r"[\s\-()]", "", t)
    if re.fullmatch(r"\+\d{8,15}", digits):
        return digits
    t = t.lstrip("@")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", t):
        return "@" + t
    return ""


def new_topic() -> str:
    """A private, unguessable ntfy topic name (the name works like a password)."""
    return "jarvis-" + secrets.token_hex(8)


def idle_seconds() -> float:
    """Seconds since the last key press or mouse move on this laptop (0 off Windows)."""
    if sys.platform != "win32":
        return 0.0
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0


class PhoneAlerts:
    def __init__(self, settings) -> None:
        self.s = settings
        self.last_reply = ""            # CallMeBot's own words from the last call, to show and say
        self.last_problem = ""
        self.last_auth_link = ""        # CallMeBot's own "authorize" page, when it sends one

    def _get(self, key, default=None):
        try:
            v = self.s[key]
        except Exception:
            return default
        return default if v is None else v

    @property
    def telegram_user(self) -> str:
        return clean_username(str(self._get("phone_call_telegram", "") or ""))

    @property
    def topic(self) -> str:
        t = str(self._get("phone_alert_ntfy_topic", "") or "").strip()
        return t if re.fullmatch(r"[A-Za-z0-9_-]{6,64}", t) else ""

    def configured(self) -> bool:
        return bool(self.telegram_user or self.topic)

    def call(self, text: str) -> tuple[bool, str]:
        user = self.telegram_user
        if not user:
            return False, "no Telegram name"
        wait = call_wait_left()
        if wait > 0:
            mins = max(1, round(wait / 60))
            self.last_problem = "busy"
            self.last_reply = (f"(Jarvis didn't ask CallMeBot: it was called less than a minute ago or said 'too many "
                               f"requests', so Jarvis is waiting about {mins} more minute{'s' if mins != 1 else ''}.)")
            log.info("phone call held back for %.0f s so CallMeBot doesn't block you", wait)
            return False, "busy"
        q = urllib.parse.urlencode({"user": user, "text": text[:250],
                                    "lang": str(self._get("phone_call_voice", "en-GB-Standard-B")),
                                    "rpt": "2"})
        try:
            status, body = http_get(f"{CALLMEBOT_URL}?{q}")
        except Exception as exc:
            log.warning("phone call failed: %s", exc)
            self.last_reply, self.last_problem = str(exc)[:200], "no internet"
            return False, "no internet"
        self.last_reply = reply_text(body)
        problem = call_problem(status, body)
        self.last_problem = problem
        self.last_auth_link = auth_link(body) if problem == "not allowed yet" else ""
        _note_call(busy=problem == "busy")
        log.info("CallMeBot replied (%s) for %s: %s", status, user, self.last_reply or "(nothing)")
        if problem:
            log.warning("phone call not placed: %s", problem)
            return False, problem
        return True, "called"

    def notify(self, title: str, text: str) -> tuple[bool, str]:
        topic = self.topic
        if not topic:
            return False, "no ntfy topic"
        try:
            status, body = http_get(NTFY_URL + topic, data=text.encode("utf-8"),
                                    headers={"Title": title.encode("ascii", "ignore").decode() or "Jarvis",
                                             "Priority": "urgent", "Tags": "bell"})
        except Exception as exc:
            log.warning("phone notification failed: %s", exc)
            return False, "no internet"
        if status >= 400:
            log.warning("phone notification refused (%s): %s", status, body[:200])
            return False, f"refused ({status})"
        return True, "notified"

    def notify_with_picture(self, title: str, text: str, picture: bytes | None = None,
                            reply_topic: str = "", buttons: list[str] | None = None) -> tuple[bool, str]:
        """An urgent ntfy notification, with a picture (like a screenshot of Claude) and quick-reply buttons.
        A button press, or a message typed on the reply page, goes to `reply_topic`, which only Jarvis reads."""
        topic = self.topic
        if not topic:
            return False, "no ntfy topic"
        headers = {"Title": title.encode("ascii", "ignore").decode() or "Jarvis", "Priority": "urgent",
                   "Tags": "bell"}
        actions = []
        if reply_topic:
            for b in (buttons or [])[:2]:
                actions.append(f"http, {b}, {NTFY_URL}{reply_topic}, method=POST, body={b}, clear=true")
            actions.append(f"view, Type a reply, {NTFY_URL}{reply_topic}")
        if actions:
            headers["Actions"] = "; ".join(a.replace(";", ",") for a in actions)
        clean = text.replace("\n", " ").encode("ascii", "ignore").decode()[:300]
        try:
            if picture:
                headers["Message"] = clean
                headers["Filename"] = "screen.png"
                status, body = http_get(NTFY_URL + topic, data=picture, headers=headers, method="PUT")
            else:
                status, body = http_get(NTFY_URL + topic, data=text.encode("utf-8"), headers=headers)
        except Exception as exc:
            log.warning("phone notification failed: %s", exc)
            return False, "no internet"
        if status >= 400:
            log.warning("phone notification refused (%s): %s", status, body[:200])
            return False, f"refused ({status})"
        return True, "notified"

    def alert(self, text: str, title: str = "Jarvis") -> list[str]:
        """Rings the phone (Telegram call) and/or sends the urgent notification. Returns what worked."""
        done = []
        if self.telegram_user:
            ok, _ = self.call(text)
            if ok:
                done.append("call")
        if self.topic:
            ok, _ = self.notify(title, text)
            if ok:
                done.append("notification")
        return done


def read_replies(topic: str, since: str = "", timeout: float = 25) -> tuple[list[str], str]:
    """New messages on your private reply topic (what you tapped or typed on the phone), oldest first,
    and the id to ask 'since' next time. Uses ntfy's poll: no account needed."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", topic or ""):
        return [], since
    url = f"{NTFY_URL}{topic}/json?poll=1&since={since or '1m'}"
    try:
        status, body = http_get(url, timeout=timeout)
    except Exception as exc:
        log.warning("couldn't read your phone replies: %s", exc)
        return [], since
    out, last = [], since
    for line in (body or "").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("event") != "message":
            continue
        last = item.get("id") or last
        msg = str(item.get("message") or "").strip()
        if msg:
            out.append(msg[:2000])
    return out, last
