"""What appears on screen when Jarvis wakes up: a turning star galaxy (default) or the blue energy orb.

A frameless, see-through, click-through window that floats above everything.
It breathes while listening, swirls while thinking and pulses with the voice
while Jarvis speaks. Drawn with plain QPainter, so it runs on any laptop.
"""

from __future__ import annotations

import math
import random
import threading
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget


class OrbState:
    """Shared between Jarvis (worker thread) and the orb window (UI thread)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.visible = False
        self.mode = "listening"        # listening | thinking | speaking
        self.level = 0.0               # 0..1 loudness of Jarvis's voice right now

    def show(self) -> None:
        with self._lock:
            self.visible = True

    def hide(self) -> None:
        with self._lock:
            self.visible = False
            self.mode = "listening"
            self.level = 0.0

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self.mode = mode
            if mode != "speaking":
                self.level = 0.0

    def set_level(self, level: float) -> None:
        with self._lock:
            self.level = max(0.0, min(1.0, level))

    def snapshot(self) -> tuple[bool, str, float]:
        with self._lock:
            return self.visible, self.mode, self.level


def _fibonacci_sphere(n: int) -> list[tuple[float, float, float]]:
    pts = []
    golden = math.pi * (3 - math.sqrt(5))
    for i in range(n):
        y = 1 - (i / (n - 1)) * 2
        r = math.sqrt(max(0.0, 1 - y * y))
        a = golden * i
        pts.append((math.cos(a) * r, y, math.sin(a) * r))
    return pts


class OrbPainter:
    """All the drawing, separate from the window so it can be rendered to an image."""

    def __init__(self, size: int = 460) -> None:
        self.size = size
        self.radius = size * 0.2
        self.points = _fibonacci_sphere(170)
        self.particles: list[list[float]] = []   # x, y, vx, vy, life, max_life, size
        self.t = 0.0
        self.spin = 0.0
        self.level = 0.0          # smoothed voice level
        self.opacity = 0.0
        self._spawn_debt = 0.0

    def step(self, dt: float, visible: bool, mode: str, level: float) -> None:
        self.t += dt
        target_op = 1.0 if visible else 0.0
        self.opacity += (target_op - self.opacity) * min(1.0, dt * (5.0 if visible else 3.5))

        if mode == "speaking":
            # fast attack, slower release, so it bounces with the syllables
            k = 18.0 if level > self.level else 6.0
            self.level += (level - self.level) * min(1.0, dt * k)
        elif mode == "thinking":
            self.level += (0.25 + 0.12 * math.sin(self.t * 9) - self.level) * min(1.0, dt * 6)
        else:
            self.level += (0.04 * (1 + math.sin(self.t * 2.2)) - self.level) * min(1.0, dt * 4)

        speed = {"thinking": 2.6, "speaking": 1.0 + 1.5 * self.level}.get(mode, 0.55)
        self.spin += dt * speed

        # particles streaming off the surface
        cx = cy = self.size / 2
        rate = (30 + 260 * self.level + (90 if mode == "thinking" else 0)) * self.opacity
        self._spawn_debt += rate * dt
        while self._spawn_debt >= 1 and len(self.particles) < 360:
            self._spawn_debt -= 1
            a = random.uniform(0, 2 * math.pi)
            r = self.radius * (0.95 + 0.1 * random.random())
            v = random.uniform(35, 90) * (1 + 2.8 * self.level)
            if mode == "thinking":       # swirl
                a2 = a + math.pi / 2
                vx, vy = math.cos(a) * v * 0.6 + math.cos(a2) * v * 0.8, math.sin(a) * v * 0.6 + math.sin(a2) * v * 0.8
            else:
                vx, vy = math.cos(a) * v, math.sin(a) * v
            life = random.uniform(0.6, 1.5)
            self.particles.append([cx + math.cos(a) * r, cy + math.sin(a) * r, vx, vy, life, life,
                                   random.uniform(1.4, 3.6)])
        self._spawn_debt = min(self._spawn_debt, 5)
        alive = []
        for p in self.particles:
            p[0] += p[2] * dt
            p[1] += p[3] * dt
            p[2] *= 0.985
            p[3] *= 0.985
            p[4] -= dt
            if p[4] > 0:
                alive.append(p)
        self.particles = alive

    def paint(self, p: QPainter) -> None:
        if self.opacity < 0.01:
            return
        s = self.size
        c = QPointF(s / 2, s / 2)
        lvl = self.level
        r = self.radius * (1 + 0.20 * lvl + 0.015 * math.sin(self.t * 2.1))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setOpacity(self.opacity)
        p.setPen(Qt.PenStyle.NoPen)

        # outer glow
        g = QRadialGradient(c, r * (2.15 + 0.5 * lvl))
        g.setColorAt(0.0, QColor(60, 170, 255, 150))
        g.setColorAt(0.35, QColor(30, 120, 255, 70))
        g.setColorAt(1.0, QColor(10, 60, 200, 0))
        p.setBrush(g)
        p.drawEllipse(c, r * (2.15 + 0.5 * lvl), r * (2.15 + 0.5 * lvl))

        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)

        # energy tendrils whipping off the surface
        n_tendrils = 7
        for k in range(n_tendrils):
            base = k * 2 * math.pi / n_tendrils + self.t * 0.35 * (1 if k % 2 else -1)
            length = r * (0.25 + 0.6 * lvl + 0.12 * math.sin(self.t * 3.1 + k * 1.7))
            length = min(length, self.size / 2 - r * 0.92 - 12)
            if length < r * 0.12:
                continue
            for width, alpha in ((7.0, 40), (3.2, 90), (1.3, 200)):
                path = QPainterPath()
                steps = 14
                for i in range(steps + 1):
                    f = i / steps
                    dist = r * 0.92 + length * f
                    wob = math.sin(f * 6 - self.t * 9 + k) * (4 + 8 * lvl) * f
                    ang = base + wob / max(dist, 1)
                    pt = QPointF(c.x() + math.cos(ang) * dist, c.y() + math.sin(ang) * dist)
                    if i == 0:
                        path.moveTo(pt)
                    else:
                        path.lineTo(pt)
                pen = QPen(QColor(110, 210, 255, int(alpha * (0.5 + 0.5 * min(1.0, lvl * 2 + 0.3)))))
                pen.setWidthF(width)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)
        p.setPen(Qt.PenStyle.NoPen)

        # energy particles
        for x, y, _vx, _vy, life, max_life, size in self.particles:
            f = life / max_life
            col = QColor(120 + int(100 * f), 210 + int(40 * f), 255, int(210 * f))
            p.setBrush(col)
            p.drawEllipse(QPointF(x, y), size * (0.6 + 0.6 * f), size * (0.6 + 0.6 * f))

        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        # the sphere body, lit from the upper left so it reads as 3D
        body = QRadialGradient(c, r, QPointF(c.x() - r * 0.35, c.y() - r * 0.4))
        body.setColorAt(0.0, QColor(170, 235, 255, 245))
        body.setColorAt(0.25, QColor(60, 160, 255, 240))
        body.setColorAt(0.75, QColor(10, 70, 190, 235))
        body.setColorAt(1.0, QColor(5, 25, 90, 225))
        p.setBrush(body)
        p.drawEllipse(c, r, r)

        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)

        # rotating lattice of light points on the sphere surface
        cos_s, sin_s = math.cos(self.spin), math.sin(self.spin)
        tilt = 0.45 + 0.1 * math.sin(self.t * 0.7)
        cos_t, sin_t = math.cos(tilt), math.sin(tilt)
        for x, y, z in self.points:
            x1 = x * cos_s + z * sin_s
            z1 = -x * sin_s + z * cos_s
            y2 = y * cos_t - z1 * sin_t
            z2 = y * sin_t + z1 * cos_t
            depth = (z2 + 1) / 2          # 0 back .. 1 front
            a = int(40 + 190 * depth)
            rad = 0.9 + 1.8 * depth
            p.setBrush(QColor(150, 230, 255, a))
            p.drawEllipse(QPointF(c.x() + x1 * r * 0.98, c.y() + y2 * r * 0.98), rad, rad)

        # orbit rings that turn in 3D
        for i, (speed, tilt_deg, col) in enumerate(((0.8, 20, QColor(90, 200, 255, 170)),
                                                  (-0.55, -35, QColor(120, 160, 255, 130)))):
            p.save()
            p.translate(c)
            p.rotate(tilt_deg + math.degrees(self.t * 0.15 * (i + 1)))
            squash = abs(math.cos(self.t * speed)) * 0.55 + 0.08
            pen = QPen(col)
            pen.setWidthF(1.6 + 2.0 * lvl)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            rr = r * (1.45 + 0.15 * i + 0.25 * lvl)
            p.drawEllipse(QRectF(-rr, -rr * squash, rr * 2, rr * 2 * squash))
            p.restore()
        p.setPen(Qt.PenStyle.NoPen)

        # bright pulsing core
        core_r = r * (0.42 + 0.45 * lvl)
        core = QRadialGradient(c, core_r)
        core.setColorAt(0.0, QColor(255, 255, 255, 230))
        core.setColorAt(0.4, QColor(150, 230, 255, 150))
        core.setColorAt(1.0, QColor(40, 140, 255, 0))
        p.setBrush(core)
        p.drawEllipse(c, core_r, core_r)

        # rim light
        rim = QRadialGradient(c, r * 1.12)
        rim.setColorAt(0.82, QColor(0, 0, 0, 0))
        rim.setColorAt(0.9, QColor(120, 220, 255, int(110 + 120 * lvl)))
        rim.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setBrush(rim)
        p.drawEllipse(c, r * 1.12, r * 1.12)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)


# ----------------------------------------------------------------------------- galaxy
_STAR_COLOURS = (                       # (r, g, b), weight
    ((255, 255, 255), 0.42),
    ((205, 228, 255), 0.36),            # pale blue
    ((150, 200, 255), 0.08),            # blue
    ((255, 196, 140), 0.14),            # warm orange
)


def _pick_colour(rnd: random.Random) -> tuple[int, int, int]:
    x = rnd.random()
    for col, w in _STAR_COLOURS:
        if x < w:
            return col
        x -= w
    return _STAR_COLOURS[0][0]


def _smooth(edge0: float, edge1: float, x: float) -> float:
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3 - 2 * t)


class GalaxyPainter:
    """A slowly turning spiral galaxy of glowing stars.

    Listening: it drifts and twinkles. Thinking: it spins faster and the core
    brightens. Speaking: the core flares and a ripple runs out through the arms
    with every syllable. When it appears, the stars swirl out from the centre.
    """

    ARMS = 2

    def __init__(self, size: int = 460, seed: int = 7) -> None:
        self.size = size
        self.radius = size * 0.40
        self.particles: list = []       # kept so the window code can clear it
        self.t = 0.0
        self.spin = 0.0
        self.level = 0.0
        self.opacity = 0.0
        self.unfold = 0.0               # 0 = all stars in the core, 1 = full galaxy
        self.mode = "listening"
        self._sprites: dict = {}
        rnd = random.Random(seed)
        self.stars: list[list] = []     # u, angle offset, scatter, size, colour, twinkle phase, twinkle speed, bright
        n = max(380, min(1100, int(size * 1.9)))
        for _ in range(n):
            kind = rnd.random()
            if kind < 0.84:             # on a spiral arm
                arm = rnd.randrange(self.ARMS)
                u = 0.07 + 0.93 * rnd.random() ** 0.85
                off = arm * 2 * math.pi / self.ARMS
                spread = 0.012 + 0.022 * u
                scatter = (rnd.gauss(0, spread), rnd.gauss(0, spread * 2.5))
            elif kind < 0.92:           # dust between the arms
                u = 0.1 + 0.95 * rnd.random()
                off = rnd.uniform(0, 2 * math.pi)
                scatter = (0.0, 0.0)
            else:                        # the crowded core
                u = abs(rnd.gauss(0, 0.07))
                off = rnd.uniform(0, 2 * math.pi)
                scatter = (0.0, 0.0)
            bright = rnd.random() < (0.11 if kind < 0.84 else 0.02)
            size_px = rnd.uniform(2.0, 3.6) if bright else rnd.uniform(0.6, 1.6)
            self.stars.append([u, off, scatter, size_px, _pick_colour(rnd),
                               rnd.uniform(0, 2 * math.pi), rnd.uniform(1.2, 4.0), bright, kind < 0.84])

    # how far round the arm a star sits, for a given distance from the centre
    @staticmethod
    def _wind(u: float) -> float:
        return 3.4 * math.pi * u ** 0.8

    def step(self, dt: float, visible: bool, mode: str, level: float) -> None:
        self.t += dt
        self.mode = mode
        target_op = 1.0 if visible else 0.0
        self.opacity += (target_op - self.opacity) * min(1.0, dt * (4.0 if visible else 3.0))
        if visible:
            self.unfold = min(1.0, self.unfold + dt / 1.4)
        elif self.opacity < 0.02:
            self.unfold = 0.0

        if mode == "speaking":
            k = 18.0 if level > self.level else 5.0
            self.level += (level - self.level) * min(1.0, dt * k)
        elif mode == "thinking":
            self.level += (0.22 + 0.1 * math.sin(self.t * 7) - self.level) * min(1.0, dt * 5)
        else:
            self.level += (0.03 * (1 + math.sin(self.t * 1.6)) - self.level) * min(1.0, dt * 3)

        speed = {"thinking": 1.5, "speaking": 0.3 + 0.9 * self.level}.get(mode, 0.14)
        # spin a little faster while it unfolds, for the swirl-in
        speed += 2.2 * (1 - self.unfold)
        self.spin += dt * speed

        # stars drift slowly outward along the arms and come back in at the centre
        drift = dt * (0.012 + (0.05 if mode == "thinking" else 0.0))
        for st in self.stars:
            if st[8]:
                st[0] += drift
                if st[0] > 1.04:
                    st[0] -= 0.97

    def _sprite(self, colour: tuple[int, int, int], radius: int):
        """A soft round glow, drawn once and reused, so hundreds of stars stay cheap."""
        from PySide6.QtGui import QImage

        key = (colour, radius)
        img = self._sprites.get(key)
        if img is None:
            d = radius * 2 + 2
            img = QImage(d, d, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.GlobalColor.transparent)
            q = QPainter(img)
            q.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            g = QRadialGradient(QPointF(d / 2, d / 2), radius)
            r, gg, b = colour
            g.setColorAt(0.0, QColor(255, 255, 255, 255))
            g.setColorAt(0.12, QColor(r, gg, b, 235))
            g.setColorAt(0.35, QColor(r, gg, b, 90))
            g.setColorAt(1.0, QColor(r, gg, b, 0))
            q.setPen(Qt.PenStyle.NoPen)
            q.setBrush(g)
            q.drawEllipse(QPointF(d / 2, d / 2), radius, radius)
            q.end()
            self._sprites[key] = img
        return img

    def paint(self, p: QPainter) -> None:
        if self.opacity < 0.01:
            return
        s = self.size
        c = QPointF(s / 2, s / 2)
        lvl = self.level
        R = self.radius * (1 + 0.05 * lvl)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setOpacity(self.opacity)
        p.setPen(Qt.PenStyle.NoPen)

        # a soft patch of night sky behind the stars, so they show on any wallpaper
        sky = QRadialGradient(c, s / 2)
        sky.setColorAt(0.0, QColor(6, 8, 18, 240))
        sky.setColorAt(0.72, QColor(4, 6, 14, 215))
        sky.setColorAt(1.0, QColor(2, 3, 8, 0))
        p.setBrush(sky)
        p.drawEllipse(c, s / 2, s / 2)

        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)

        # faint haze along the middle
        haze_r = R * (0.45 + 0.08 * lvl)
        haze = QRadialGradient(c, haze_r)
        haze.setColorAt(0.0, QColor(110, 125, 180, int(40 + 28 * lvl)))
        haze.setColorAt(1.0, QColor(20, 30, 60, 0))
        p.setBrush(haze)
        p.drawEllipse(c, haze_r, haze_r)

        unfold = _smooth(0.0, 1.0, self.unfold)
        tilt = 0.9 + 0.03 * math.sin(self.t * 0.3)        # seen slightly from above
        bright_boost = 1.0 + 0.9 * lvl + (0.25 if self.mode == "thinking" else 0.0)
        ripple = lvl * 0.06
        small_brush = QColor()
        for u, off, scatter, size_px, colour, phase, tw, bright, on_arm in self.stars:
            uu = u * unfold
            if on_arm:
                ang = off + self._wind(u) - self.spin
            else:
                ang = off - self.spin * (1.0 if u > 0.2 else 1.6)
            dist = uu * R * (1 + ripple * math.sin(u * 14 - self.t * 9))
            ca, sa = math.cos(ang), math.sin(ang)
            sr, st_ = scatter[0] * unfold * R, scatter[1] * unfold * R   # across and along the arm
            x = c.x() + ca * (dist + sr) - sa * st_
            y = c.y() + (sa * (dist + sr) + ca * st_) * tilt
            fade = _smooth(1.04, 0.86, u) * (0.35 + 0.65 * _smooth(0.0, 0.12, u) if on_arm else 1.0)
            twinkle = 0.72 + 0.28 * math.sin(self.t * tw + phase)
            a = max(0.0, min(1.0, fade * twinkle * (0.55 + 0.45 * bright_boost)))
            if a < 0.03:
                continue
            if bright:
                rad = int(round(size_px * (2.2 + 1.4 * lvl)))
                img = self._sprite(colour, max(3, rad))
                p.setOpacity(self.opacity * a)
                p.drawImage(QPointF(x - img.width() / 2, y - img.height() / 2), img)
            else:
                small_brush.setRgb(colour[0], colour[1], colour[2], int(255 * a))
                p.setOpacity(self.opacity)
                p.setBrush(small_brush)
                rr = size_px * (1 + 0.5 * lvl)
                p.drawEllipse(QPointF(x, y), rr, rr)
        p.setOpacity(self.opacity)

        # the bright white heart of the galaxy
        core_r = R * (0.11 + 0.12 * lvl + 0.015 * math.sin(self.t * 2.0))
        if self.mode == "thinking":
            core_r *= 1.12
        core = QRadialGradient(c, core_r * 2.2)
        core.setColorAt(0.0, QColor(255, 255, 255, 255))
        core.setColorAt(0.16, QColor(255, 250, 240, 230))
        core.setColorAt(0.45, QColor(200, 215, 255, 90))
        core.setColorAt(1.0, QColor(120, 140, 220, 0))
        p.setBrush(core)
        p.drawEllipse(c, core_r * 2.2, core_r * 2.2 * tilt)

        # a soft four-point sparkle on the core while Jarvis talks
        if lvl > 0.08:
            p.save()
            p.translate(c)
            p.rotate(math.degrees(self.t * 0.2))
            length = R * (0.25 + 0.5 * lvl)
            for k in range(2):
                g = QRadialGradient(QPointF(0, 0), length)
                g.setColorAt(0.0, QColor(255, 255, 255, int(160 * lvl)))
                g.setColorAt(1.0, QColor(200, 220, 255, 0))
                p.setBrush(g)
                p.drawRect(QRectF(-length, -1.4, length * 2, 2.8)) if k == 0 else \
                    p.drawRect(QRectF(-1.4, -length, 2.8, length * 2))
            p.restore()
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)


def make_painter(size: int = 460, style: str = "galaxy"):
    """The galaxy (default) or the older blue energy orb."""
    if str(style).strip().lower() in ("orb", "blue orb", "sphere", "ball"):
        return OrbPainter(size)
    return GalaxyPainter(size)


class OrbWindow(QWidget):
    def __init__(self, state: OrbState, size: int = 460, position: str = "center", style: str = "galaxy") -> None:
        super().__init__()
        self.state = state
        self.painter_ = make_painter(size, style)
        self.position = position
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(size, size)
        self._last = time.monotonic()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(33)        # ~30 frames a second

    def spot(self) -> tuple[int, int, int]:
        """Where the orb sits on screen: left, top and size. The start-up galaxy glides to here."""
        w = self.width()
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return self.x(), self.y(), w
        geo = screen.availableGeometry()
        x, y = {
            "bottom-right": (geo.right() - w - 10, geo.bottom() - w - 10),
            "top-right": (geo.right() - w - 10, geo.top() + 10),
            "bottom-left": (geo.left() + 10, geo.bottom() - w - 10),
        }.get(self.position, (geo.center().x() - w // 2, geo.center().y() - w // 2))
        return x, y, w

    def _place(self) -> None:
        if QGuiApplication.primaryScreen() is None:
            return
        x, y, _w = self.spot()
        self.move(x, y)

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.1, now - self._last)
        self._last = now
        visible, mode, level = self.state.snapshot()
        if visible and not self.isVisible():
            self._place()
            self.show()
            self.raise_()
        self.painter_.step(dt, visible, mode, level)
        if not visible and self.painter_.opacity < 0.01:
            if self.isVisible():
                self.hide()
                self.painter_.particles.clear()
            return
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
        p = QPainter(self)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.GlobalColor.transparent)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        self.painter_.paint(p)
        p.end()
