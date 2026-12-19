"""Jarvis's royal chant: "All hail to King Kabir, sir!" to a short melody over a brass fanfare.

The words come from the normal speaking voice, each word made at its own pitch and speed, then
placed on the beat. It is a sung *style*: a speaking voice can't truly sing.
"""
from __future__ import annotations

import math
import random
import re
from array import array

RATE = 24000
BEAT = 0.42                     # seconds per beat (about 140 beats a minute)
BASE_HZ = 112.0                 # roughly where the British voice speaks

# the tune for six words: rises like a royal salute, the last word held
MELODY = [0, 5, 4, 7, 9, 12]    # semitones above the first note
BEATS = [1.0, 1.5, 0.6, 1.5, 1.6, 2.6]


def words_of(line: str) -> list[str]:
    return [w for w in (re.sub(r"[^\w'-]", "", p) for p in line.split()) if w]


def tune_for(n: int) -> list[tuple[int, float]]:
    """(semitones, beats) for each of n words; the last word always lands on the top note, held."""
    if n <= 0:
        return []
    if n == len(MELODY):
        return list(zip(MELODY, BEATS))
    out = []
    for i in range(n):
        pos = round(i * (len(MELODY) - 1) / max(1, n - 1))
        out.append((MELODY[pos], BEATS[pos] if i == n - 1 else min(1.5, BEATS[pos])))
    return out


def pitch_for(semitones: int) -> str:
    return f"+{round(BASE_HZ * (2 ** (semitones / 12) - 1) * 0.75)}Hz"   # a little narrower: easier on the voice


def speed_for(beats: float) -> str:
    return "-40%" if beats >= 2 else "-25%" if beats >= 1.2 else "-5%"


def trim(samples, threshold: int = 500):
    """Cut the silence the voice service puts before and after each word."""
    n = len(samples)
    start, end = 0, n
    while start < n and abs(samples[start]) < threshold:
        start += 1
    while end > start and abs(samples[end - 1]) < threshold:
        end -= 1
    pad = RATE // 50
    return samples[max(0, start - pad):min(n, end + pad)]


def _brass_table(size: int = 2048) -> list[float]:
    """One cycle of a bright, brassy tone (strong low harmonics)."""
    amps = [1.0, 0.75, 0.6, 0.45, 0.3, 0.2, 0.12, 0.08]
    table = [sum(a * math.sin(2 * math.pi * (k + 1) * i / size) for k, a in enumerate(amps)) for i in range(size)]
    peak = max(abs(v) for v in table) or 1.0
    return [v / peak for v in table]


_TABLE = _brass_table()


def _note(out: list[float], start: float, length: float, freq: float, volume: float) -> None:
    size = len(_TABLE)
    s0, n = int(start * RATE), int(length * RATE)
    step = freq * size / RATE
    attack, release = int(0.03 * RATE), int(min(0.25, length / 2) * RATE)
    phase = 0.0
    for i in range(n):
        j = s0 + i
        if j >= len(out):
            break
        env = min(1.0, i / attack) if i < attack else 1.0
        if i > n - release:
            env *= (n - i) / release
        vib = 1.0 + 0.004 * math.sin(2 * math.pi * 5.5 * i / RATE)
        out[j] += volume * env * _TABLE[int(phase) % size]
        phase += step * vib


def _drum(out: list[float], start: float, volume: float) -> None:
    rnd = random.Random(7)
    s0 = int(start * RATE)
    for i in range(int(0.35 * RATE)):
        j = s0 + i
        if j >= len(out):
            break
        decay = math.exp(-i / (0.07 * RATE))
        boom = math.sin(2 * math.pi * 65 * i / RATE)
        out[j] += volume * decay * (0.75 * boom + 0.25 * rnd.uniform(-1, 1))


C4 = 261.63


def _hz(semi: int, base: float = C4) -> float:
    return base * 2 ** (semi / 12)


def fanfare(seconds: float, intro: float | None = None) -> array:
    """A brass fanfare: a rising call, then a soft held chord under the singing, then a final chord."""
    intro = 1.3 if intro is None else intro
    total = max(seconds, intro + 1.2)
    mix = [0.0] * int(total * RATE)
    _drum(mix, 0.0, 0.5)
    for k, semi in enumerate([0, 4, 7]):                 # C E G call
        _note(mix, k * 0.22, 0.24, _hz(semi), 0.32)
    _note(mix, 0.66, intro - 0.66 + 0.1, _hz(12), 0.34)   # high C held
    _note(mix, 0.66, intro - 0.66 + 0.1, _hz(7), 0.2)
    body = total - intro - 1.0
    if body > 0:                                         # quiet chord under the voice
        for semi in (-12, -5, 0, 4):
            _note(mix, intro, body + 0.2, _hz(semi), 0.07)
    end = total - 1.0
    _drum(mix, end, 0.55)
    for semi in (-12, 0, 4, 7, 12):                      # big final chord
        _note(mix, end, 1.0, _hz(semi), 0.2)
    return _to_pcm(mix)


def _to_pcm(mix: list[float], volume: float = 1.0) -> array:
    peak = max((abs(v) for v in mix), default=0.0)
    scale = 26000 * volume / peak if peak > 0 else 0.0
    return array("h", (int(max(-32767, min(32767, v * scale))) for v in mix))


def make_song(line: str, synth, fanfare: bool = True) -> array:
    """The chant as 16-bit samples at 24 kHz. `synth(text, rate=..., pitch=...)` makes each word."""
    words = words_of(line)
    tune = tune_for(len(words))
    parts = []
    for word, (semi, beats) in zip(words, tune):
        parts.append((trim(synth(word, rate=speed_for(beats), pitch=pitch_for(semi))), beats))
    intro = 1.3 if fanfare else 0.2
    t = intro
    placed = []
    for samples, beats in parts:
        placed.append((t, samples))
        t = max(t + beats * BEAT, t + len(samples) / RATE + 0.04)
    total = t + 1.1
    if fanfare:
        backing = globals()["fanfare"](total, intro)
        mix = [v / 32768.0 * 0.55 for v in backing]
    else:
        mix = [0.0] * int(total * RATE)
    for start, samples in placed:
        s0 = int(start * RATE)
        if s0 + len(samples) > len(mix):
            mix.extend([0.0] * (s0 + len(samples) - len(mix)))
        for i, v in enumerate(samples):
            mix[s0 + i] += v / 32768.0
    return _to_pcm(mix, 0.95)
