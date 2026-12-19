"""
The start-up show when Jarvis wakes, in one smooth piece, big-bang style:

  1. code pours down the screen while rings turn and the systems load;
  2. everything is pulled into one bright point in the middle;
  3. it blasts outward: a flash, shock waves and thousands of sparks;
  4. out of the blast a universe forms: stars, glowing nebulae and the galaxy;
  5. the galaxy shrinks into its place on screen and stays there as Jarvis.

The sound follows the picture: typing and a rising hum, a rushing pull-in,
a deep boom, a shimmering chord while the universe forms, then a chime.

Everything here is drawn and synthesised by this file: no film footage,
images or sound clips are used.
"""

from __future__ import annotations

import functools
import math
import random
import threading
import time
from array import array

# ------------------------------------------------------------ the timeline --
# fractions of the whole show
CODE_END = 0.40        # code, rings and loading bar until here
PULL_START = 0.34      # then everything is pulled into the centre...
BLAST = 0.46           # ...and blasts outward here
FORM_START = 0.49      # the universe forms...
FORM_END = 0.82        # ...until here
SHRINK_START = 0.84    # then the galaxy glides into its place on screen


def smooth(a: float, b: float, x: float) -> float:
    """0 before a, 1 after b, an S-curve in between."""
    if b == a:
        return 1.0 if x >= b else 0.0
    t = max(0.0, min(1.0, (x - a) / (b - a)))
    return t * t * (3 - 2 * t)


def ease_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def phase(p: float) -> str:
    """Which part of the show is on, for a progress p from 0 to 1."""
    if p < PULL_START:
        return "code"
    if p < BLAST:
        return "pull"
    if p < FORM_START:
        return "blast"
    if p < SHRINK_START:
        return "universe"
    return "settle"


# ----------------------------------------------------------------- sound ----
RATE = 22050


def boot_sound(seconds: float = 7.0, rate: int = RATE, seed: int | None = None) -> array:
    """16-bit mono samples, timed to the picture. Made once per length, then reused."""
    return array("h", _boot_sound(round(float(seconds), 3), rate, seed))


@functools.lru_cache(maxsize=4)
def _boot_sound(seconds: float, rate: int, seed: int | None) -> array:
    rnd = random.Random(7 if seed is None else seed)
    n = int(seconds * rate)
    out = [0.0] * n
    blast = int(BLAST * n)
    two_pi = 2 * math.pi

    # 1. a hum that rises while the systems load, and swells into the pull
    ph = 0.0
    for i in range(blast):
        t = i / blast
        f = 55 + 160 * t * t
        ph += two_pi * f / rate
        env = min(1.0, t * 5) * (0.5 + 0.9 * t * t)
        out[i] += 0.10 * env * (math.sin(ph) + 0.4 * math.sin(2 * ph) + 0.2 * math.sin(3.01 * ph))

    # 2. typing clicks and data blips while the code pours
    pos = int(0.03 * n)
    end_typing = int(CODE_END * n)
    click = int(0.006 * rate)
    while pos < end_typing:
        amp = rnd.uniform(0.14, 0.26)
        tone = rnd.uniform(1800, 3200)
        for k in range(click):
            if pos + k < n:
                out[pos + k] += amp * math.exp(-k / (click / 4)) * (
                    rnd.uniform(-1, 1) * 0.7 + 0.3 * math.sin(two_pi * tone * k / rate))
        pos += int(rate * rnd.uniform(0.022, 0.07))
    blip = int(0.045 * rate)
    for _ in range(int(seconds * 2.5)):
        start = rnd.randint(int(0.08 * n), max(int(0.08 * n) + 1, end_typing))
        f = rnd.choice([1200, 1600, 2000, 2400])
        for k in range(blip):
            if start + k < n:
                out[start + k] += 0.06 * math.sin(two_pi * f * k / rate) * (1 - k / blip)

    # 3. the pull-in: a rushing noise that rises and tightens, cut dead at the blast
    pull = int(PULL_START * n)
    lp = 0.0
    for i in range(pull, blast):
        t = (i - pull) / max(1, blast - pull)
        cut = 0.02 + 0.35 * t * t                      # opens up as it rushes in
        lp += cut * (rnd.uniform(-1, 1) - lp)
        out[i] += 0.55 * (t ** 2.2) * lp

    # 4. the boom: a crack, a deep falling thump and a long rumble
    crack = int(0.05 * rate)
    for k in range(crack):
        if blast + k < n:
            out[blast + k] += 0.9 * rnd.uniform(-1, 1) * math.exp(-k / (crack / 5))
    ph = 0.0
    lp = 0.0
    boom_len = min(n - blast, int(2.4 * rate))
    for k in range(boom_len):
        t = k / rate
        f = 28 + 80 * math.exp(-t * 6)                 # falls from about 108 Hz to 28 Hz
        ph += two_pi * f / rate
        env = math.exp(-t * 1.9)
        lp += 0.04 * (rnd.uniform(-1, 1) - lp)         # low rumble
        out[blast + k] += env * (0.95 * math.sin(ph) + 0.35 * math.sin(0.5 * ph)) + 1.6 * env * lp

    # 5. the universe forming: a slow shimmering chord and twinkling sparkles
    form = int(FORM_START * n)
    chime_at = int(0.88 * n)
    notes = [110.0, 164.8, 220.0, 277.2, 329.6, 440.0]
    phases = [0.0] * len(notes)
    for i in range(form, n):
        t = (i - form) / max(1, n - form)
        env = smooth(0.0, 0.35, t) * (1 - 0.6 * smooth(0.75, 1.0, t))
        s_ = 0.0
        for j, f in enumerate(notes):
            phases[j] += two_pi * f * (1 + 0.003 * math.sin(i / rate * (1.3 + j))) / rate
            s_ += math.sin(phases[j]) / (1 + j * 0.35)
        out[i] += 0.07 * env * s_
    ping = int(0.25 * rate)
    for _ in range(int(seconds * 4)):
        start = rnd.randint(form, max(form + 1, chime_at))
        f = rnd.choice([1760.0, 2093.0, 2637.0, 3136.0, 3520.0])
        amp = rnd.uniform(0.03, 0.07)
        for k in range(ping):
            if start + k < n:
                out[start + k] += amp * math.sin(two_pi * f * k / rate) * math.exp(-k / (ping / 6))

    # 6. a bright chime as the galaxy settles into place
    for k in range(n - chime_at):
        t = k / rate
        swell = math.exp(-t * 3.0)
        out[chime_at + k] += 0.20 * swell * (math.sin(two_pi * 659.3 * t) + 0.7 * math.sin(two_pi * 987.8 * t)
                                             + 0.4 * math.sin(two_pi * 1318.5 * t))

    # fade the very end so it never clicks, then make it loud and clear
    tail = min(n, int(0.08 * rate))
    for k in range(tail):
        out[n - 1 - k] *= k / tail
    peak = max(1e-9, max(abs(x) for x in out))
    scale = 0.9 * 32767 / peak
    return array("h", (int(x * scale) for x in out))


# ------------------------------------------------------------------ text ----
_WORDS = ["neural", "core", "voice", "matrix", "sync", "vector", "quantum", "route", "signal", "memory",
          "cortex", "kernel", "stream", "relay", "cipher", "pulse", "lattice", "node", "array", "uplink"]
STATUS_LINES = [
    "Loading speech recognition core",
    "Checking voice print",
    "Connecting AI brain",
    "Linking weather and knowledge sources",
    "Loading personal settings",
    "Calibrating voice synthesiser",
    "All systems online",
]


def code_line(rnd: random.Random) -> str:
    w = rnd.choice(_WORDS)
    v = rnd.choice(_WORDS)
    kind = rnd.randrange(9)
    if kind == 0:
        return f"def {w}_{v}(x): return core.{rnd.choice(_WORDS)}(x * {rnd.randint(2, 99)})"
    if kind == 1:
        return f"0x{rnd.getrandbits(32):08X}  0x{rnd.getrandbits(32):08X}  0x{rnd.getrandbits(16):04X}"
    if kind == 2:
        return f"[ OK ] mount /sys/{w}/{v}"
    if kind == 3:
        return f"{w}.weights[{rnd.randint(0, 4095)}] = {rnd.uniform(-1, 1):+.6f}"
    if kind == 4:
        return f"load_module('{w}_{v}') ... {rnd.randint(1, 99)}ms"
    if kind == 5:
        return f"for i in range({rnd.randint(64, 8192)}): {w}[i] ^= {v}[i >> {rnd.randint(1, 7)}]"
    if kind == 6:
        return f">> handshake {w}:{rnd.randint(1000, 9999)} -> {v}:{rnd.randint(1000, 9999)}  ACK"
    if kind == 7:
        return "".join(rnd.choice("01") for _ in range(rnd.randint(24, 48)))
    return f"{w.upper()}_{v.upper()} = {rnd.randint(0, 2**20)}  # {rnd.choice(['calibrated', 'synced', 'stable'])}"


# --------------------------------------------------------------- state ----
class BootState:
    """Shared between Jarvis (worker thread) and the boot window (UI thread)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started = 0.0
        self.seconds = 0.0
        self.length = 7.0               # how long the last show was, kept after it ends
        self.name = "sir"

    def start(self, seconds: float, name: str = "sir") -> None:
        with self._lock:
            self.started = time.monotonic()
            self.seconds = seconds
            self.length = seconds
            self.name = name

    def progress(self) -> float | None:
        """0..1 while the show runs, None otherwise."""
        with self._lock:
            if not self.seconds:
                return None
            p = (time.monotonic() - self.started) / self.seconds
            if p >= 1.0:
                self.seconds = 0.0
                return None
            return max(0.0, p)



def make_window(state: BootState, orb_window=None):
    """The full-screen window. Built only when Qt is running. With `orb_window`, the galaxy that
    forms out of the blast glides into the orb's place and simply becomes the orb."""
    from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QRadialGradient
    from PySide6.QtWidgets import QWidget

    from orb import GalaxyPainter

    class BootWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.state = state
            self.orb_window = orb_window
            self.rnd = random.Random()
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                                | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.mono = QFont("Consolas", 10)
            self.mono.setStyleHint(QFont.StyleHint.Monospace)
            self.big = QFont("Segoe UI", 30, QFont.Weight.Light)
            self.mid = QFont("Consolas", 12)
            self.wide = QFont("Segoe UI", 16, QFont.Weight.Light)
            self.wide.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 6)
            self.columns: list[dict] = []
            self.sparks: list[tuple] = []
            self.sky: list[tuple] = []
            self.clouds: list[tuple] = []
            self.galaxy = None
            self.handoff = False
            self.handed = False
            self.running = False
            self.linger_until = 0.0
            self.length = 7.0
            self.p = 0.0
            self.clock = 0.0
            self._last = time.monotonic()
            self.timer = QTimer(self)
            self.timer.timeout.connect(self._tick)
            self.timer.start(16)                       # about 60 frames a second

        # --- getting ready for one show
        def _setup(self, w: int | None = None, h: int | None = None) -> None:
            if w is None or h is None:
                screen = QGuiApplication.primaryScreen()
                if screen is not None:
                    self.setGeometry(screen.geometry())
                w, h = self.width(), self.height()
            self.W, self.H = max(320, w), max(240, h)
            W, H = self.W, self.H
            self.length = max(1.0, float(self.state.length or 7.0))
            rnd = self.rnd
            self.columns = []
            x = 10
            while x < W:
                self.columns.append({"x": x, "speed": rnd.uniform(160, 460), "offset": rnd.uniform(0, 400),
                                     "lines": [code_line(rnd) for _ in range(90)], "alpha": rnd.randint(60, 150)})
                x += rnd.choice([260, 320, 380]) + 20
            short = min(W, H)
            diag = math.hypot(W, H)
            # sparks thrown out by the blast
            colours = [(255, 255, 255), (170, 225, 255), (110, 190, 255), (255, 210, 150), (200, 160, 255)]
            self.sparks = []
            for _ in range(560):
                ang = rnd.uniform(0, 2 * math.pi)
                reach = diag * 0.55 * rnd.uniform(0.15, 1.0) ** 0.6
                self.sparks.append((math.cos(ang), math.sin(ang), reach, rnd.uniform(0.7, 1.6),
                                    rnd.choice(colours), rnd.uniform(0.8, 2.6)))
            # the star field that lights up as the universe forms
            self.sky = []
            for _ in range(int(220 + W * H / 9000)):
                self.sky.append((rnd.uniform(0, W), rnd.uniform(0, H), rnd.uniform(0.5, 1.9),
                                 rnd.uniform(FORM_START, FORM_START + 0.22), rnd.uniform(0, 6.3),
                                 rnd.uniform(1.0, 3.5), rnd.choice(colours)))
            # glowing clouds of gas
            tints = [(120, 60, 220), (40, 110, 255), (0, 170, 200), (220, 70, 170), (90, 80, 255), (30, 150, 255)]
            self.clouds = []
            for i in range(7):
                ang = rnd.uniform(0, 2 * math.pi)
                self.clouds.append((math.cos(ang), math.sin(ang), short * rnd.uniform(0.12, 0.48),
                                    short * rnd.uniform(0.22, 0.46), tints[i % len(tints)], rnd.uniform(0.5, 1.0),
                                    rnd.uniform(0.0, 0.08)))
            # the galaxy: the same kind and size as the orb, so it can become the orb
            size = self.orb_window.width() if self.orb_window is not None else 460
            self.galaxy = GalaxyPainter(size)
            self.galaxy.opacity = 0.0
            self.galaxy.unfold = 0.0
            self.handoff = (self.orb_window is not None
                            and isinstance(getattr(self.orb_window, "painter_", None), GalaxyPainter))
            self.handed = False
            self.big_scale = short * 0.98 / size
            self.target = (W / 2, H / 2)
            if self.handoff:
                try:
                    gx, gy, gw = self.orb_window.spot()
                    me = self.geometry().topLeft() if w is None or self.isVisible() else None
                    ox, oy = (me.x(), me.y()) if me is not None else (0, 0)
                    self.target = (gx - ox + gw / 2, gy - oy + gw / 2)
                except Exception:
                    self.handoff = False

        # --- the clock
        def _tick(self) -> None:
            now = time.monotonic()
            dt = min(0.1, now - self._last)
            self._last = now
            p = self.state.progress()
            if p is None:
                if not self.running:
                    if self.isVisible():
                        self.hide()
                    return
                # the show is over: hold the last frame until the orb has taken over
                p = 1.0
                if not self.linger_until:
                    self.linger_until = now + 0.7
                self._hand_over(now)
                orb_up = self.orb_window is None or not self.handoff or self.orb_window.isVisible()
                if orb_up or now > self.linger_until:
                    self.running = False
                    self.linger_until = 0.0
                    self.hide()
                    return
            elif not self.running:
                self._setup()
                self.running = True
                self.linger_until = 0.0
                self.clock = 0.0
                self.show()
                self.raise_()
            self.advance(p, dt)
            self.update()

        def advance(self, p: float, dt: float) -> None:
            self.p = p
            self.clock += dt
            for c in self.columns:
                c["offset"] += c["speed"] * dt
                if self.rnd.random() < 0.25:
                    c["lines"].append(code_line(self.rnd))
                    if len(c["lines"]) > 120:
                        c["lines"] = c["lines"][-120:]
            g = self.galaxy
            if g is not None and not self.handed:
                g.step(dt, True, "listening", 0.0)
                g.unfold = smooth(FORM_START + 0.02, FORM_END, p)
                g.opacity = smooth(FORM_START, FORM_START + 0.06, p)
                if not self.handoff:
                    g.opacity *= 1 - smooth(SHRINK_START, 0.98, p)

        def _hand_over(self, now: float) -> None:
            """Give the galaxy to the orb window, so the orb is this very galaxy, mid-spin."""
            if self.handed or not self.handoff or self.galaxy is None:
                return
            visible = self.orb_window.state.snapshot()[0]
            if not visible:
                return
            self.galaxy.unfold = 1.0
            self.galaxy.opacity = 1.0
            self.orb_window.painter_ = self.galaxy
            self.orb_window._last = now
            self.handed = True

        # --- drawing
        def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
            q = QPainter(self)
            self.draw(q, self.p, self.width(), self.height())
            q.end()

        def draw(self, q, p: float, w: int, h: int) -> None:
            q.setRenderHint(QPainter.RenderHint.Antialiasing)
            cx, cy = w / 2, h / 2
            diag = math.hypot(w, h)
            short = min(w, h)
            k_ = max(0.55, min(1.4, short / 1080))         # fit small and big screens
            t = self.clock
            since_blast = max(0.0, (p - BLAST) * self.length)

            # the dark backdrop, which melts away as the galaxy settles
            back = smooth(0.0, 0.06, p) * (1 - smooth(0.86, 1.0, p))
            deep = smooth(BLAST, FORM_START + 0.05, p)
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            q.fillRect(QRectF(0, 0, w, h), QColor(int(2 - 1 * deep), int(8 - 5 * deep), int(18 - 8 * deep),
                                                  int(238 * back)))
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

            # 1-2. code, rings and loading, then everything pulled into the centre with a twist
            if p < BLAST:
                pull = smooth(PULL_START, BLAST, p)
                fade = smooth(0.0, 0.06, p) * (1 - 0.5 * pull) * (1 - smooth(BLAST - 0.04, BLAST, p))
                q.save()
                q.translate(cx, cy)
                q.rotate(160 * pull ** 2)
                shrink = max(0.01, 1 - pull ** 1.4)
                q.scale(shrink, shrink)
                q.translate(-cx, -cy)
                self._draw_code(q, w, h, fade)
                self._draw_rings(q, cx, cy - 60 * k_ * (1 - pull), k_, t, p, fade, w)
                q.restore()
                # streaks of light rushing in towards the middle
                rush = smooth(PULL_START, PULL_START + 0.03, p) * (1 - smooth(BLAST - 0.01, BLAST, p))
                if rush > 0.01:
                    q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
                    line = QPen()
                    line.setCapStyle(Qt.PenCapStyle.RoundCap)
                    span = BLAST - PULL_START
                    for i, (dx, dy, reach, life, col, size) in enumerate(self.sparks[:240]):
                        tt = ((p - PULL_START) / span * (1.2 + life * 0.8) + (i % 7) / 7) % 1.0
                        d1 = reach * 1.1 * (1 - tt) ** 2
                        d0 = reach * 1.1 * (1 - max(0.0, tt - 0.12)) ** 2
                        line.setColor(QColor(col[0], col[1], col[2], int(200 * rush * min(1.0, tt * 3))))
                        line.setWidthF(size * 0.8)
                        q.setPen(line)
                        q.drawLine(QPointF(cx + dx * d0, cy + dy * d0), QPointF(cx + dx * d1, cy + dy * d1))
                    q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
                # a bright point gathering in the middle
                gather = smooth(PULL_START + 0.02, BLAST, p)
                if gather > 0:
                    q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
                    r = 20 + 160 * gather ** 2
                    g = QRadialGradient(QPointF(cx, cy), r)
                    g.setColorAt(0.0, QColor(255, 255, 255, int(255 * gather)))
                    g.setColorAt(0.25, QColor(170, 225, 255, int(200 * gather)))
                    g.setColorAt(1.0, QColor(40, 120, 255, 0))
                    q.setPen(Qt.PenStyle.NoPen)
                    q.setBrush(g)
                    q.drawEllipse(QPointF(cx, cy), r, r)
                    q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
                return

            # 4. the universe: distant stars switching on, and the galaxy spiralling out of the blast
            fade_out = 1 - smooth(0.88, 1.0, p)
            q.setPen(Qt.PenStyle.NoPen)
            star = QColor()
            for x, y, size, appear, ph, tw, col in self.sky:
                a = smooth(appear, appear + 0.08, p) * fade_out * (0.55 + 0.45 * math.sin(t * tw + ph))
                if a < 0.03:
                    continue
                star.setRgb(col[0], col[1], col[2], int(235 * a))
                q.setBrush(star)
                q.drawEllipse(QPointF(x, y), size, size)
            g = self.galaxy
            if g is not None and g.opacity > 0.01:
                m = smooth(SHRINK_START, 0.985, p) if self.handoff else 0.0
                gx = cx + (self.target[0] - cx) * m
                gy = cy + (self.target[1] - cy) * m
                sc = self.big_scale + (1.0 - self.big_scale) * m
                q.save()
                q.translate(gx - g.size / 2 * sc, gy - g.size / 2 * sc)
                q.scale(sc, sc)
                g.paint(q)
                q.restore()
                q.setOpacity(1.0)

            # glowing clouds of gas, pushed out by the blast
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
            gas = smooth(BLAST, FORM_START + 0.16, p) * (1 - smooth(0.80, 0.95, p))
            if gas > 0.01:
                spread = ease_out(since_blast / 2.2)
                for dx, dy, dist, rad, col, strength, wob in self.clouds:
                    x = cx + dx * dist * spread
                    y = cy + dy * dist * spread * 0.8
                    r = rad * (0.4 + 0.6 * spread) * (1 + wob * math.sin(t * 0.7 + dist))
                    neb = QRadialGradient(QPointF(x, y), r)
                    a = int(70 * gas * strength)
                    neb.setColorAt(0.0, QColor(col[0], col[1], col[2], a))
                    neb.setColorAt(0.5, QColor(col[0], col[1], col[2], a // 3))
                    neb.setColorAt(1.0, QColor(col[0], col[1], col[2], 0))
                    q.setBrush(neb)
                    q.drawEllipse(QPointF(x, y), r, r)

            # 3. the blast: shock waves, flying sparks and a flash
            if since_blast < 2.0:
                for delay, width, col in ((0.0, 26, (200, 235, 255)), (0.10, 14, (120, 190, 255)),
                                          (0.24, 8, (190, 150, 255))):
                    tt = (since_blast - delay) / 1.5
                    if 0 < tt < 1:
                        r = ease_out(tt) * diag * 0.62
                        pen = QPen(QColor(col[0], col[1], col[2], int(230 * (1 - tt) ** 1.6)),
                                   max(1.0, width * (1 - tt)))
                        q.setPen(pen)
                        q.setBrush(Qt.BrushStyle.NoBrush)
                        q.drawEllipse(QPointF(cx, cy), r, r * 0.92)
                line = QPen()
                line.setCapStyle(Qt.PenCapStyle.RoundCap)
                for dx, dy, reach, life, col, size in self.sparks:
                    tt = since_blast / life
                    if tt >= 1:
                        continue
                    d1 = ease_out(tt) * reach
                    d0 = ease_out(max(0.0, tt - 0.07)) * reach
                    a = (1 - tt) ** 1.3
                    white = max(0.0, 1 - tt * 3)
                    line.setColor(QColor(int(col[0] + (255 - col[0]) * white), int(col[1] + (255 - col[1]) * white),
                                         int(col[2] + (255 - col[2]) * white), int(255 * a)))
                    line.setWidthF(size * (1.4 - tt))
                    q.setPen(line)
                    q.drawLine(QPointF(cx + dx * d0, cy + dy * d0), QPointF(cx + dx * d1, cy + dy * d1))
                flash = math.exp(-since_blast * 4.5)
                if flash > 0.01:
                    q.setPen(Qt.PenStyle.NoPen)
                    fl = QRadialGradient(QPointF(cx, cy), diag * (0.25 + 0.5 * (1 - flash)))
                    fl.setColorAt(0.0, QColor(255, 255, 255, int(255 * flash)))
                    fl.setColorAt(0.3, QColor(190, 230, 255, int(200 * flash)))
                    fl.setColorAt(1.0, QColor(60, 120, 255, 0))
                    q.setBrush(fl)
                    q.drawRect(QRectF(0, 0, w, h))
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

            # a quiet greeting under the new universe
            words = smooth(0.66, 0.74, p) * (1 - smooth(0.84, 0.90, p))
            if words > 0.01:
                q.setFont(self.wide)
                q.setPen(QColor(210, 235, 255, int(235 * words)))
                q.drawText(QRectF(0, cy + short * 0.40, w, 40), Qt.AlignmentFlag.AlignCenter,
                           f"WELCOME HOME, {self.state.name.upper()}")

        def _draw_code(self, q, w: int, h: int, fade: float) -> None:
            q.setFont(self.mono)
            lh = 16
            pen = QColor()
            for c in self.columns:
                lines = c["lines"]
                first = int(c["offset"] / lh)
                shift = c["offset"] % lh
                rows = h // lh + 2
                for row in range(rows):
                    idx = (first + row) % len(lines)
                    y = h - (row * lh - shift)
                    a = int(c["alpha"] * fade * (0.35 + 0.65 * (1 - row / rows)))
                    if a <= 2:
                        continue
                    pen.setRgb(70, 200, 255, a)
                    q.setPen(pen)
                    q.drawText(QPointF(c["x"], y), lines[idx])

        def _draw_rings(self, q, cx: float, cy: float, k_: float, t: float, p: float, fade: float, w: int) -> None:
            done_at = PULL_START - 0.01                    # the bar is full just before the pull
            q.setPen(Qt.PenStyle.NoPen)
            q.setBrush(QColor(2, 10, 24, int(235 * fade)))
            q.drawEllipse(QPointF(cx, cy), 285 * k_, 285 * k_)
            spin = 1 + 6 * smooth(PULL_START, BLAST, p)    # the rings spin up as they are pulled in
            for i, (r, span, speed, width) in enumerate(
                    [(150, 220, 70, 3), (180, 90, -110, 2), (205, 300, 40, 1), (235, 60, 160, 4), (120, 140, -60, 2)]):
                r *= k_
                q.setPen(QPen(QColor(90, 210, 255, int(210 * fade)), width))
                start = (t * speed * spin + i * 50) % 360
                q.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), int(start * 16), int(span * 16))
            for k in range(60):                            # tick marks
                ang = k / 60 * 2 * math.pi + t * 0.4 * spin
                r1, r2 = 255 * k_, (262 if k % 5 else 272) * k_
                q.setPen(QPen(QColor(90, 210, 255, int(150 * fade)), 1))
                q.drawLine(QPointF(cx + r1 * math.cos(ang), cy + r1 * math.sin(ang)),
                           QPointF(cx + r2 * math.cos(ang), cy + r2 * math.sin(ang)))
            q.setFont(self.big)
            q.setPen(QColor(200, 240, 255, int(255 * fade)))
            title = "IGNITION" if p >= PULL_START else ("SYSTEMS ONLINE" if p >= done_at else "INITIALISING")
            q.drawText(QRectF(cx - 300, cy - 40, 600, 50), Qt.AlignmentFlag.AlignCenter, title)
            q.setFont(self.mid)
            q.drawText(QRectF(cx - 300, cy + 10, 600, 30), Qt.AlignmentFlag.AlignCenter,
                       f"{min(100, int(p / done_at * 100))}%")
            bw = min(700, max(540, w * 0.5))
            bx, by = cx - bw / 2, cy + 300 * k_
            q.setPen(QPen(QColor(90, 210, 255, int(200 * fade)), 1))
            q.setBrush(Qt.BrushStyle.NoBrush)
            q.drawRect(QRectF(bx, by, bw, 10))
            q.fillRect(QRectF(bx + 2, by + 2, (bw - 4) * min(1.0, p / done_at), 6),
                       QColor(90, 210, 255, int(230 * fade)))
            q.fillRect(QRectF(bx - 16, by + 14, bw + 32, 22 + len(STATUS_LINES) * 20),
                       QColor(2, 10, 24, int(235 * fade)))
            shown = min(len(STATUS_LINES), int(p / done_at * len(STATUS_LINES)) + 1)
            for i in range(shown):
                line = STATUS_LINES[i]
                last = i == len(STATUS_LINES) - 1
                if last:
                    line = f"All systems online. Welcome home, {self.state.name}."
                done = i < shown - 1 or p >= done_at
                q.setPen(QColor(150, 230, 255, int(230 * fade)) if done else QColor(255, 255, 255, int(230 * fade)))
                q.drawText(QPointF(bx, by + 34 + i * 20),
                           line if last else f"{line} {'.' * 6} {'OK' if done else '...'}")

    return BootWindow()
