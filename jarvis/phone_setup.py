"""A small window to let Jarvis ring your phone. No file editing needed."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import jarvis as J  # noqa: E402
import phone  # noqa: E402
from PySide6.QtCore import Qt, QTimer, QUrl  # noqa: E402
from PySide6.QtGui import QDesktopServices, QGuiApplication  # noqa: E402
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QLineEdit, QPushButton,  # noqa: E402
                               QSizePolicy, QVBoxLayout, QWidget)

STYLE = """
QWidget { background: #0b1220; color: #dbeafe; font-size: 14px; }
QLineEdit { background: #111c33; border: 1px solid #3b82f6; border-radius: 6px; padding: 8px; color: #ffffff; }
QLineEdit[readOnly="true"] { font-family: Consolas, monospace; }
QPushButton { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 9px 18px; }
QPushButton:disabled { background: #334155; color: #94a3b8; }
QPushButton#plain { background: #1e293b; }
QLabel#title { font-size: 18px; color: #7dd3fc; }
QLabel#head { font-size: 15px; color: #93c5fd; padding-top: 10px; }
"""

BOT_LINK = "https://t.me/CallMeBot_txtbot"
LOGIN_LINK = "https://api2.callmebot.com/txt/login.php"     # CallMeBot's own page to allow calls


class PhoneWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Jarvis - Phone calls")
        self.setMinimumWidth(640)
        self.setStyleSheet(STYLE)
        settings = J.Settings()
        topic = str(settings["phone_alert_ntfy_topic"] or "").strip() or phone.new_topic()
        self.topic = topic

        title = QLabel("Let Jarvis call your phone when a job is done")
        title.setObjectName("title")
        head1 = QLabel("Telegram call: your phone rings and a voice reads the message (free)")
        head1.setObjectName("head")
        steps = QLabel("1. Install Telegram on your phone and sign in.\n"
                       "2. Click 'Allow on the web' below, sign in with Telegram on CallMeBot's page and allow it.\n"
                       "    This is what lets CallMeBot CALL you (a /start in the bot is often only for texts).\n"
                       "3. In Telegram: Settings > Privacy and Security > Calls > 'Who can call me':\n"
                       "    choose Everybody (or add CallMeBot under Always allow). Otherwise no call arrives.\n"
                       "4. Type your Telegram username below (Telegram > Settings shows it, it starts with @).\n"
                       "    No username? Tap Username in Telegram's settings and make one. A phone number with\n"
                       "    the country code (+91...) also works if Telegram lets everybody find you by number.")
        open_bot = QPushButton("Open the bot in Telegram")
        open_bot.setObjectName("plain")
        open_bot.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(BOT_LINK)))
        allow_web = QPushButton("Allow on the web")
        allow_web.setObjectName("plain")
        allow_web.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.auth_link or LOGIN_LINK)))
        self.auth_link = ""
        self.allow_web = allow_web

        self.box = QLineEdit(str(settings["phone_call_telegram"] or ""))
        self.box.setPlaceholderText("@yourname  or  +91...")
        self.box.returnPressed.connect(self.save)

        head2 = QLabel("Also, if you like: a loud notification in the free ntfy app")
        head2.setObjectName("head")
        ntfy_help = QLabel("Install ntfy on your phone, tap +, and type this topic name (it's private to you):")
        self.topic_box = QLineEdit(topic)
        self.topic_box.setReadOnly(True)
        copy_btn = QPushButton("Copy")
        copy_btn.setObjectName("plain")
        copy_btn.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.topic))

        self.save_btn = QPushButton("Save and test call")
        self.save_btn.clicked.connect(self.save)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("plain")
        close_btn.clicked.connect(self.close)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        for label in (title, head1, steps, head2, ntfy_help):
            label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
            label.setMinimumHeight(label.sizeHint().height())

        lay = QVBoxLayout(self)
        lay.addWidget(title)
        lay.addWidget(head1)
        lay.addWidget(steps)
        bot_row = QHBoxLayout()
        bot_row.addWidget(open_bot)
        bot_row.addWidget(self.allow_web)
        bot_row.addStretch(1)
        lay.addLayout(bot_row)
        lay.addWidget(self.box)
        lay.addWidget(head2)
        lay.addWidget(ntfy_help)
        row = QHBoxLayout()
        row.addWidget(self.topic_box)
        row.addWidget(copy_btn)
        lay.addLayout(row)
        buttons = QHBoxLayout()
        buttons.addWidget(self.save_btn)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)
        lay.addLayout(buttons)
        lay.addWidget(self.result)
        for label in self.findChildren(QLabel):          # never squash the text on big-font screens
            if not label.wordWrap():
                label.setMinimumHeight(label.sizeHint().height())
        self.result.setMinimumHeight(self.result.fontMetrics().height() * 6)
        self.adjustSize()
        self._outcome: str | None = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._check)

    def save(self) -> None:
        raw = self.box.text().strip()
        user = phone.clean_username(raw)
        if raw and not user:
            self.result.setText("That doesn't look like a Telegram username or a phone number with +country code.")
            return
        J.write_settings_values({"phone_call_telegram": user, "phone_alert_ntfy_topic": self.topic})
        self.box.setText(user)
        self.save_btn.setEnabled(False)
        self.result.setText("Saved. Calling your phone now..." if user else
                            "Saved. Sending a test notification to the ntfy app...")
        values = {"phone_call_telegram": user, "phone_alert_ntfy_topic": self.topic,
                  "phone_call_voice": "en-GB-Standard-B"}

        def work() -> None:
            alerts = phone.PhoneAlerts(values)
            text = f"{phone.part_of_day()}. This is Jarvis. This is a test. Phone alerts are working."
            parts = []
            if user:
                ok, why = alerts.call(text)
                if alerts.last_auth_link:
                    self.auth_link = alerts.last_auth_link     # CallMeBot's own allow page for this account
                said = f'\nCallMeBot replied: "{alerts.last_reply}"' if alerts.last_reply else ""
                if why == "not allowed yet":
                    said += "\nNext: click 'Allow on the web' above, allow CallMeBot there, wait 2 minutes, test once."
                parts.append(("CallMeBot took the call. Your phone should ring within a minute: answer it in "
                              "Telegram. If it doesn't ring, check step 3 above." + said) if ok else
                             ("The call didn't go through. " + phone.CALL_FIXES.get(why, phone.CALL_FIXES["error"])
                              + said))
            ok, _ = alerts.notify("Jarvis", text)
            parts.append("A test notification went to the ntfy topic." if ok else
                         "The ntfy notification didn't go through.")
            self._outcome = " ".join(parts)

        threading.Thread(target=work, daemon=True).start()
        self.timer.start(200)

    def _check(self) -> None:
        if self._outcome is None:
            return
        self.timer.stop()
        self.result.setText(self._outcome)
        self._outcome = None
        self.save_btn.setEnabled(True)


def main() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    w = PhoneWindow()
    w.show()
    app.exec()


if __name__ == "__main__":
    main()
