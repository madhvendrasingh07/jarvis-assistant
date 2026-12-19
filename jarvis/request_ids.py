"""Jarvis V17: every spoken request gets its own number, so an old answer is never spoken for a
new question, and a dropped question never ends up in the AI's memory of the chat."""

from __future__ import annotations

import logging
import re
import threading
import time

log = logging.getLogger("jarvis")


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower()).split())


class Request:
    def __init__(self, tracker: "RequestTracker", rid: int, text: str, conf=None, engine: str = "",
                 hear_seconds: float | None = None) -> None:
        self.tracker = tracker
        self.id = rid
        self.text = text
        self.conf = conf
        self.engine = engine or "?"
        self.hear_seconds = hear_seconds
        self.started = time.monotonic()
        self.cancelled = threading.Event()
        self.why = ""
        self.route = "command"
        self.status = "done"
        self.marks: dict[str, float] = {}

    def live(self) -> bool:
        """Still the request Jarvis is working on, and not cancelled."""
        return not self.cancelled.is_set() and self.tracker.current is self

    def cancel(self, why: str) -> None:
        if not self.cancelled.is_set():
            self.why = why
            self.cancelled.set()

    def mark(self, name: str) -> None:
        self.marks[name] = round(time.monotonic() - self.started, 2)


class RequestTracker:
    def __init__(self) -> None:
        self.current: Request | None = None
        self.count = 0
        self._lock = threading.Lock()
        self._last_text = ""
        self._last_at = 0.0

    def is_duplicate(self, text: str, window: float = 2.0) -> bool:
        """The same sentence again within a couple of seconds (an echo, or heard twice): run it once."""
        return bool(_norm(text)) and _norm(text) == self._last_text and time.monotonic() - self._last_at < window

    def new(self, text: str, conf=None, engine: str = "", hear_seconds: float | None = None) -> Request:
        with self._lock:
            if self.current is not None:
                self.current.cancel(f"newer request #{self.count + 1}")
            self.count += 1
            req = Request(self, self.count, text, conf, engine, hear_seconds)
            self.current = req
            self._last_text, self._last_at = _norm(text), time.monotonic()
        return req

    def cancel_current(self, why: str) -> Request | None:
        req = self.current
        if req is not None:
            req.cancel(why)
        return req

    def finish(self, req: Request, status: str | None = None) -> None:
        if status:
            req.status = status
        if req.cancelled.is_set() and req.status in ("done", "spoken"):
            req.status = "cancelled"
        sure = "?" if req.conf is None else f"{req.conf:.2f}"
        heard_in = "" if req.hear_seconds is None else f", {req.hear_seconds:.1f} s to hear"
        marks = " ".join(f"{k}={v}s" for k, v in req.marks.items())
        log.info("REQUEST #%d | heard: %r | sure: %s (%s%s) | went to: %s | %s%s | total %.1f s",
                 req.id, req.text, sure, req.engine, heard_in, req.route, req.status,
                 f" ({req.why})" if req.why else "", time.monotonic() - req.started)
        if marks:
            log.info("REQUEST #%d timings: %s", req.id, marks)
