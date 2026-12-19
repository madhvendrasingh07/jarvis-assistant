"""A small window to paste a ChatGPT, Claude or Gemini key for Jarvis. No file editing needed."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import jarvis as J  # noqa: E402
from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import (QApplication, QCheckBox, QHBoxLayout, QLabel, QLineEdit,  # noqa: E402
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

STYLE = """
QWidget { background: #0b1220; color: #dbeafe; font-size: 14px; }
QLineEdit { background: #111c33; border: 1px solid #3b82f6; border-radius: 6px; padding: 8px;
            color: #ffffff; font-family: Consolas, monospace; }
QPushButton { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 9px 18px; }
QPushButton:disabled { background: #334155; color: #94a3b8; }
QPushButton#plain { background: #1e293b; }
QLabel#title { font-size: 18px; color: #7dd3fc; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #3b82f6; border-radius: 3px; background: #111c33; }
QCheckBox::indicator:checked { background: #3b82f6; }
"""


class KeyWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Jarvis - Paste AI key")
        self.setMinimumWidth(640)
        self.setStyleSheet(STYLE)

        title = QLabel("Paste your ChatGPT, Claude or Gemini key")
        title.setObjectName("title")
        help_text = QLabel("ChatGPT keys start with sk- (from platform.openai.com > API keys).\n"
                           "Claude keys start with sk-ant- (from console.anthropic.com > API keys).\n"
                           "Gemini keys start with AQ. or AIza (from aistudio.google.com > Get API key).\n"
                           "Jarvis works out which one it is by itself.")
        help_text.setWordWrap(False)          # never cut off a line on screens with big text
        for label in (title, help_text):
            label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

        self.box = QLineEdit()
        self.box.setEchoMode(QLineEdit.Password)
        self.box.setPlaceholderText("Right-click > Paste, or press Ctrl+V")
        self.box.returnPressed.connect(self.save)

        self.show_key = QCheckBox("Show key")
        self.show_key.toggled.connect(lambda on: self.box.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))

        self.save_btn = QPushButton("Save and test")
        self.save_btn.clicked.connect(self.save)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("plain")
        close_btn.clicked.connect(self.close)

        self.result = QLabel("")
        self.result.setWordWrap(True)
        f = QFont()
        f.setPointSize(11)
        self.result.setFont(f)

        buttons = QHBoxLayout()
        buttons.addWidget(self.show_key)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)
        buttons.addWidget(self.save_btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(12)
        lay.addWidget(title)
        lay.addWidget(help_text)
        lay.addWidget(self.box)
        lay.addLayout(buttons)
        lay.addWidget(self.result)

        self._job: dict | None = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)

    def say(self, text: str, good: bool | None = None) -> None:
        color = {True: "#4ade80", False: "#f87171", None: "#dbeafe"}[good]
        self.result.setStyleSheet(f"color: {color};")
        self.result.setText(text)
        self.setMinimumHeight(self.sizeHint().height())   # grow to show the whole message
        if self.height() < self.minimumHeight():
            self.resize(self.width(), self.minimumHeight())

    def save(self) -> None:
        key = J.clean_key(self.box.text())
        problem = J.check_key_shape(key)
        if problem:
            self.say(problem, False)
            return
        try:
            brand, replaced = J.save_key(key)
        except Exception as exc:
            self.say(f"Couldn't save the key: {type(exc).__name__}. Try again, or restart the laptop.", False)
            return
        note = " (Your old settings file had a mistake, so I made a fresh one and kept a copy.)" if replaced else ""
        self.say(f"Saved. Jarvis will use {brand}. Checking the key now...{note}")
        self.save_btn.setEnabled(False)
        job: dict = {}
        self._job = job
        settings = J.Settings()

        def work() -> None:
            job["result"] = J.test_ai_key(key, settings)

        threading.Thread(target=work, daemon=True).start()
        self._timer.start(200)

    def _poll(self) -> None:
        if not self._job or "result" not in self._job:
            return
        self._timer.stop()
        ok, message = self._job["result"]
        self.save_btn.setEnabled(True)
        self.say(message + (" You can close this window." if ok else ""), ok)
        if ok:
            self.box.clear()


def main() -> int:
    J.setup_logging()
    app = QApplication.instance() or QApplication(sys.argv)
    w = KeyWindow()
    w.setWindowFlag(Qt.WindowStaysOnTopHint, True)
    w.show()
    w.raise_()
    w.activateWindow()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
