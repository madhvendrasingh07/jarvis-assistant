"""Jarvis V17 hearing helpers.

faster-whisper hears your sentence after the wake word (offline, on the laptop); Vosk still listens
for "Hey Jarvis" and tells when you start and stop talking. This file also holds the small rules
that decide whether a sentence was heard well enough to act on."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from pathlib import Path

log = logging.getLogger("jarvis")

# a sentence that ends on one of these words was probably cut off ("what is the...")
CONNECTORS = {"the", "a", "an", "of", "and", "or", "but", "my", "your", "our", "their", "its",
              "because", "whether", "than"}

# what speech models tend to "hear" in silence or noise
NOISE_PHRASES = {"thank you", "thanks for watching", "thank you for watching", "you", "bye", "bye bye",
                 "subscribe", "please subscribe", "the", "uh", "um", "hmm", "okay", "so"}

STOP_PHRASES = {"stop", "wait", "be quiet", "quiet", "shut up", "stop talking", "listen", "listen to me",
                "hold on", "hold on a second", "wait a second", "wait a minute", "enough", "one second",
                "hang on", "stop stop", "okay stop", "ok stop", "no stop", "no wait"}
CONTINUE_PHRASES = {"continue", "go on", "carry on", "keep going", "continue please", "please continue",
                    "go ahead", "you can continue", "carry on please", "go on please"}


def words_of(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower()).split()


def sounds_unfinished(text: str) -> bool:
    """'what is the' -> True. The person is probably still thinking of the next word."""
    w = words_of(text)
    return bool(w) and w[-1] in CONNECTORS


def strip_echo_prefix(text: str, jarvis_said: str, most: int = 4) -> str:
    """After you interrupt, the first words heard can be Jarvis's own voice from the speakers.
    'sunny today what about tomorrow' (Jarvis said '...sunny today, sir') -> 'what about tomorrow'.
    Only leading words, only up to `most`. If every word could be Jarvis's, nothing is cut: there is
    no telling which were yours."""
    said = set(words_of(jarvis_said))
    w = words_of(text)
    cut = 0
    while cut < min(most, len(w)) and w[cut] in said:
        cut += 1
    if cut == 0 or cut >= len(w):
        return text
    return " ".join(w[cut:])


def _close(a: str, b: str) -> bool:
    """Two words a speech model may confuse when it hears Jarvis through the speakers."""
    if a == b:
        return True
    if len(a) < 3 or len(b) < 3:
        return False
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.66


def is_echo(text: str, jarvis_said: str) -> bool:
    """Was this 'sentence' only Jarvis's own voice coming back through the microphone?
    'okay sure sir' after Jarvis said 'Okay, sure, sir!' -> True. 'okay what's the time' -> False.
    True only when every word could be one of Jarvis's (allowing near misses like 'shore' for 'sure')."""
    said = words_of(jarvis_said)
    heard = [w for w in words_of(text) if w not in {"uh", "um", "hmm", "mm", "ah"}]
    if not said or not heard:
        return False
    return all(any(_close(w, s) for s in said) for w in heard)


def vosk_confidence(results: list[dict]) -> float | None:
    """Average word confidence from Vosk results (with SetWords on), 0..1, or None if unknown."""
    confs = [w.get("conf") for r in results for w in r.get("result", []) or []
             if w.get("word") not in (None, "[unk]") and isinstance(w.get("conf"), (int, float))]
    if not confs:
        return None
    return round(sum(confs) / len(confs), 3)


def whisper_confidence(segments) -> tuple[float, float]:
    """(confidence 0..1, chance it was not speech 0..1) from faster-whisper segments."""
    total, weight, no_speech = 0.0, 0.0, 0.0
    for s in segments:
        dur = max(0.05, float(getattr(s, "end", 0) or 0) - float(getattr(s, "start", 0) or 0))
        total += float(getattr(s, "avg_logprob", -1.0)) * dur
        weight += dur
        no_speech = max(no_speech, float(getattr(s, "no_speech_prob", 0.0) or 0.0))
    if not weight:
        return 0.0, 1.0
    conf = math.exp(total / weight)                       # -0.2 -> 0.82, -0.7 -> 0.50, -1.2 -> 0.30
    return round(conf * (1.0 - 0.5 * no_speech), 3), round(no_speech, 3)


def is_stop_phrase(text: str) -> bool:
    w = [x for x in words_of(text) if x not in ("jarvis", "please", "sir")]
    return " ".join(w) in STOP_PHRASES


def is_continue_phrase(text: str) -> bool:
    w = [x for x in words_of(text) if x not in ("jarvis", "sir")]
    return " ".join(w) in CONTINUE_PHRASES


class NoiseFloor:
    """Learns how loud the room is when nobody talks, so 'speech' means louder than that."""

    def __init__(self) -> None:
        self.floor = 0.01
        self.seen = 0

    def add(self, level: float, speaking: bool) -> None:
        if speaking:
            return
        self.seen += 1
        if self.seen <= 20:                                 # the first two seconds: learn the room fast
            self.floor = min(0.2, 0.8 * self.floor + 0.2 * level)
        elif level < self.floor:
            self.floor = 0.8 * self.floor + 0.2 * level   # quieter: follow quickly
        else:
            self.floor = min(0.2, 0.995 * self.floor + 0.005 * level)   # louder: follow slowly

    def threshold(self) -> float:
        return max(0.02, self.floor * 2.5)


class WhisperEars:
    """faster-whisper on the laptop's processor. Loaded once, in the background; if it isn't
    installed or the model isn't downloaded, Jarvis keeps hearing with Vosk as before."""

    def __init__(self, model_dir: Path, model: str = "small", language: str = "en", hints: str = "") -> None:
        self.model_dir = Path(model_dir)
        self.model_name = model or "small"
        self.language = None if str(language or "").lower() in ("", "auto") else language
        self.hints = hints
        self._model = None
        self._failed = False
        self._lock = threading.Lock()
        self.last_seconds = 0.0

    def path(self) -> Path:
        return self.model_dir / f"whisper-{self.model_name}"

    def installed(self) -> bool:
        import importlib.util

        try:
            if importlib.util.find_spec("faster_whisper") is None:
                return False
        except (ImportError, ValueError):
            return False
        return (self.path() / "model.bin").exists()

    def why_missing(self) -> str:
        """Plain words for the log: what is missing."""
        import importlib.util

        try:
            program = importlib.util.find_spec("faster_whisper") is not None
        except (ImportError, ValueError):
            program = False
        if not program:
            return "isn't installed (the faster-whisper program is missing)"
        if not (self.path() / "model.bin").exists():
            return f"model isn't downloaded (nothing at {self.path()})"
        return "is installed"

    def ready(self) -> bool:
        return self._model is not None

    def usable(self) -> bool:
        return not self._failed and (self._model is not None or self.installed())

    def load(self) -> bool:
        with self._lock:
            if self._model is not None:
                return True
            if self._failed:
                return False
            try:
                from faster_whisper import WhisperModel

                start = time.monotonic()
                self._model = WhisperModel(str(self.path()), device="cpu", compute_type="int8")
                log.info("faster-whisper %s ready in %.1f s", self.model_name, time.monotonic() - start)
                return True
            except Exception:
                log.exception("faster-whisper couldn't start; hearing with Vosk instead")
                self._failed = True
                return False

    def transcribe(self, pcm: bytes, rate: int = 16000) -> tuple[str, float, float]:
        """(text, confidence, chance it was not speech). Raises if Whisper can't run."""
        import numpy as np

        if not self.load():
            raise RuntimeError("faster-whisper unavailable")
        audio = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype=np.int16).astype(np.float32) / 32768.0
        if rate != 16000 and len(audio):
            n = int(len(audio) * 16000 / rate)
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)
        start = time.monotonic()
        segments, _info = self._model.transcribe(
            audio, language=self.language, beam_size=3, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 600}, condition_on_previous_text=False,
            without_timestamps=True, initial_prompt=self.hints or None)
        segments = list(segments)
        self.last_seconds = time.monotonic() - start
        text = " ".join(s.text.strip() for s in segments).strip()
        conf, no_speech = whisper_confidence(segments)
        return text, conf, no_speech


def looks_like_noise(text: str, no_speech: float, conf: float) -> bool:
    w = " ".join(words_of(text))
    if not w:
        return True
    return no_speech >= 0.6 or (w in NOISE_PHRASES and (no_speech >= 0.3 or conf < 0.6))
