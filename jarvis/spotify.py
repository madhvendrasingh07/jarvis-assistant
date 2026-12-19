"""'Jarvis, play Believer on Spotify.'

How a song gets played, fastest first:
1. Songs Jarvis has played before are remembered on the laptop (songs.json), so they start at once,
   even with no internet for the lookup.
2. Otherwise Jarvis looks the song up once on the web (no account or key needed) to find its Spotify
   link, and remembers it.
3. It opens the song in the Spotify app with spotify:track:..., which makes Spotify play it. It then
   watches Spotify's window title (it shows "Artist - Song" while music plays) to be sure it started,
   and gives it one more push if it didn't.
4. If the song can't be found, Spotify opens on its search for those words.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("jarvis")
IS_WINDOWS = sys.platform == "win32"

BROWSER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                 "Chrome/124.0 Safari/537.36")
IDLE_TITLES = {"spotify", "spotify free", "spotify premium", ""}
_ID = r"([A-Za-z0-9]{22})"
_LINK = re.compile(r"open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(track|episode)/" + _ID)

# ------------------------------------------------------------ the spoken command ----
_FILLER = re.compile(r"^(?:(?:the|a|this|that|my)\s+)?(?:(?:song|track|music|video|podcast|episode)\s+)?(?:called\s+)?")
_TAIL = re.compile(r"\s+(?:song|track|music video|video|please|for me|now)$")
_PLAY = r"(?:play|put on|start playing|listen to|i want to listen to|i wanna listen to|let me listen to|" \
        r"i want to hear|play me)"
_APP = r"(?:on|in|from|using|with|through|via)\s+(?:the\s+)?spotify(?:\s+app)?"
_PATTERNS = [
    re.compile(rf"^{_PLAY}\s+(.+?)\s+{_APP}$"),                                  # play believer on spotify
    re.compile(rf"^{_APP}\s+{_PLAY}\s+(.+)$"),                                   # on spotify play believer
    re.compile(rf"^spotify\s+{_PLAY}\s+(.+)$"),                                  # spotify play believer
    re.compile(rf"^(?:open|launch|start)\s+spotify\s+(?:and\s+|then\s+|and then\s+)?{_PLAY}\s+(.+)$"),
    re.compile(rf"^{_PLAY}\s+spotify\s+(.+)$"),                                  # play spotify believer
    re.compile(rf"^{_PLAY}\s+(.+?)\s+spotify$"),                                # play believer spotify
]
ANYTHING = {"music", "some music", "something", "songs", "some songs", "a song", "my music", "my songs",
            "my playlist", "music on it", "it", "anything", "my liked songs", "liked songs"}


def spotify_request(command: str) -> str | None:
    """The song asked for in 'play ... on Spotify', or '' for 'play music on Spotify'. None if it isn't one."""
    c = command.strip().lower()
    if c in ("play spotify", "play on spotify", "play music on spotify", "spotify play", "open spotify and play"):
        return ""
    for pat in _PATTERNS:
        m = pat.match(c)
        if m:
            return clean_song(m.group(1))
    return None


def clean_song(words: str) -> str:
    q = _TAIL.sub("", _FILLER.sub("", words.strip())).strip()
    return "" if q in ANYTHING else q


# ------------------------------------------------------------- remembered songs ----
class SongBook:
    """Songs already played: the words you said -> the Spotify link. Kept on the laptop."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, query: str) -> dict | None:
        with self.lock:
            hit = self._load().get(key(query))
        return hit if isinstance(hit, dict) and re.fullmatch(r"(track|episode):[A-Za-z0-9]{22}", str(hit.get("uri", "")).replace("spotify:", "")) else None

    def put(self, query: str, uri: str, title: str = "") -> None:
        with self.lock:
            data = self._load()
            data[key(query)] = {"uri": uri, "title": title, "at": int(time.time())}
            if len(data) > 2000:                       # keep it small: drop the oldest
                for k in sorted(data, key=lambda k: data[k].get("at", 0))[:len(data) - 2000]:
                    data.pop(k, None)
            try:
                self.path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass


def key(query: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", query.lower())).strip()


# --------------------------------------------------------- finding the song online ----
def fetch_text(url: str, timeout: float = 6.0) -> str:
    """One web page as text. Tests replace this function."""
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_AGENT, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(600_000).decode("utf-8", "replace")


def links_in(page: str) -> list[tuple[str, str]]:
    """Spotify (kind, id) links in a search results page, in order, including wrapped Bing links."""
    text = urllib.parse.unquote(urllib.parse.unquote(page.replace("&amp;", "&")))
    for enc in re.findall(r"[?&]u=a1([A-Za-z0-9_-]{20,})", page.replace("&amp;", "&")):   # Bing hides links
        try:
            text += " " + base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4)).decode("utf-8", "replace")
        except Exception:
            pass
    seen, out = set(), []
    for kind, ident in _LINK.findall(text):
        if ident not in seen:
            seen.add(ident)
            out.append((kind, ident))
    return out


def find_online(query: str, video: bool = False) -> str | None:
    """'spotify:track:...' for the words, from a quick web search. None if nothing was found."""
    kinds = ("episode", "track") if video else ("track", "episode")
    q = f"{query} site:open.spotify.com/{kinds[0]}"
    searches = ["https://www.bing.com/search?setlang=en&q=" + urllib.parse.quote_plus(q),
                "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(q),
                "https://www.bing.com/search?setlang=en&q=" + urllib.parse.quote_plus(query + " spotify")]
    for url in searches:
        try:
            found = links_in(fetch_text(url))
        except Exception as exc:
            log.info("song search failed at %s: %s", url.split("/")[2], exc)
            continue
        for want in kinds:
            for kind, ident in found:
                if kind == want:
                    return f"spotify:{kind}:{ident}"
    return None


def title_online(uri: str) -> str:
    """The song's name from Spotify's public oEmbed page, for saying it back. '' if unknown."""
    kind, ident = uri.split(":")[1:3]
    try:
        page = fetch_text("https://open.spotify.com/oembed?url=" +
                          urllib.parse.quote(f"https://open.spotify.com/{kind}/{ident}", safe=""), timeout=4)
        return str(json.loads(page).get("title") or "")[:80]
    except Exception:
        return ""


# ------------------------------------------------------------ the Spotify window ----
def window_title() -> str | None:
    """The Spotify app's window title ('Artist - Song' while playing), or None if Spotify isn't open."""
    if not IS_WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes as wt

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    titles: list[str] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def each(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0 or user32.GetWindow(hwnd, 4):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)          # query limited information
        if not handle:
            return True
        try:
            size = wt.DWORD(520)
            path = ctypes.create_unicode_buffer(520)
            if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)) and \
                    path.value.lower().endswith("\\spotify.exe"):
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value.strip() and not buf.value.startswith(("GDI+", "MSCTFIME", "Default IME")):
                    titles.append(buf.value.strip())
        finally:
            kernel32.CloseHandle(handle)
        return True

    user32.EnumWindows(each, 0)
    playing = [t for t in titles if t.lower() not in IDLE_TITLES]
    return playing[0] if playing else (titles[0] if titles else None)


def is_playing(title: str | None) -> bool:
    return bool(title) and title.strip().lower() not in IDLE_TITLES and " - " in title


def wait_until_playing(before: str | None, seconds: float, title_fn=window_title) -> str | None:
    """The new 'Artist - Song' title once Spotify starts the song, or None if it didn't in time."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        t = title_fn()
        if is_playing(t) and t != before:
            return t
        time.sleep(0.3)
    return None


# ---------------------------------------------------------------------- playing ----
class Player:
    """Plays songs in the Spotify app. open_target opens a link; app_installed says if Spotify is there."""

    def __init__(self, book: SongBook, open_target, app_installed, online=lambda: True,
                 title_fn=window_title, press_play=None) -> None:
        self.book = book
        self.open_target = open_target
        self.app_installed = app_installed
        self.online = online
        self.title_fn = title_fn
        self.press_play = press_play

    def play(self, query: str, video: bool = False, wait: float = 9.0) -> tuple[str, str]:
        """Returns (what happened, the song's name). What happened is one of: playing, opened,
        searched, offline, no_spotify."""
        installed = self.app_installed()
        if not query:
            if not installed:
                self.open_target("https://open.spotify.com")
                return "no_spotify", ""
            before = self.title_fn()
            self.open_target("spotify:")
            if is_playing(before):
                return "playing", before or ""
            time.sleep(2.5)
            if self.press_play:
                self.press_play()
            started = wait_until_playing(before, wait, self.title_fn)
            return ("playing", started) if started else ("opened", "")

        hit = self.book.get(query)
        uri, title = (hit["uri"], hit.get("title", "")) if hit else (None, "")
        if not uri:
            if not self.online():
                if installed:
                    self.open_target("spotify:search:" + urllib.parse.quote(query))
                return "offline", ""
            uri = find_online(query, video)
            if uri:
                title = title_online(uri)
                self.book.put(query, uri, title)
        if not uri:
            self.open_target(("spotify:search:" + urllib.parse.quote(query)) if installed
                             else "https://open.spotify.com/search/" + urllib.parse.quote(query))
            return "searched", ""
        kind, ident = uri.split(":")[1:3]
        if not installed:
            self.open_target(f"https://open.spotify.com/{kind}/{ident}")
            return "no_spotify", title
        before = self.title_fn()
        self.open_target(uri)
        started = wait_until_playing(before, wait, self.title_fn)
        if not started:
            log.info("Spotify didn't start the song by itself; asking again from the start")
            self.open_target(uri + "#0:00")                  # a start time makes Spotify press play
            started = wait_until_playing(before, 5, self.title_fn)
        if started:
            return "playing", started
        return "opened", title
