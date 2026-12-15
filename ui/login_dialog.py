"""Portwell Editorial split-card local login screen."""

from __future__ import annotations

import sqlite3

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.auth import AuthSession, authenticate
from ui.components import BottleGlassLogoWidget


class LoginWidget(QWidget):
    """Centered split editorial card authenticating directly against local SQLite bcrypt hashes."""

    login_succeeded = pyqtSignal(object)

    def __init__(self, conn: sqlite3.Connection, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.conn = conn
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignCenter)

        card = QFrame()
        card.setFixedSize(660, 380)
        card.setStyleSheet(
            "QFrame { background-color: #F5F2EA; border: 1px solid #2B3B4E; border-radius: 3px; }"
        )

        card_layout = QHBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        # Left Panel — Deep Navy (#16355D) Architectural Identity
        left = QFrame()
        left.setFixedWidth(260)
        left.setStyleSheet(
            "QFrame { background-color: #16355D; border: none; border-right: 1px solid #2B3B4E; }"
        )
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(28, 36, 28, 32)
        left_layout.setSpacing(12)
        left_layout.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)

        emblem = BottleGlassLogoWidget(size=56, dark_bg=True, parent=left)
        left_layout.addWidget(emblem)
        left_layout.addSpacing(8)

        brand = QLabel("YELLAPPA BAR")
        brand.setStyleSheet(
            "color: #F5F2EA; font-size: 22px; font-weight: 800; letter-spacing: 2px; background: transparent;"
        )
        left_layout.addWidget(brand)

        accent_bar = QFrame()
        accent_bar.setFixedSize(44, 3)
        accent_bar.setStyleSheet("background-color: #A83224; border: none;")
        left_layout.addWidget(accent_bar)

        est = QLabel("COUNTER BILLING &\nINVENTORY SYSTEM")
        est.setStyleSheet(
            "color: #D9E0E8; font-size: 11px; font-weight: 700; letter-spacing: 1.4px; background: transparent;"
        )
        left_layout.addWidget(est)
        left_layout.addStretch(1)

        # Right Panel — Elevated Warm Paper (#F5F2EA) Sign-In Form
        right = QFrame()
        right.setStyleSheet("QFrame { background-color: #F5F2EA; border: none; }")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(36, 36, 36, 32)
        right_layout.setSpacing(10)

        heading = QLabel("TERMINAL SIGN IN")
        heading.setStyleSheet(
            "color: #162334; font-size: 14px; font-weight: 800; letter-spacing: 1.4px; background: transparent;"
        )
        right_layout.addWidget(heading)
        right_layout.addSpacing(6)

        user_lbl = QLabel("USERNAME")
        user_lbl.setObjectName("sectionLabel")
        self.username_input = QLineEdit()
        self.username_input.setPlaceholderText("Enter username")
        self.username_input.setMinimumHeight(34)
        self.username_input.returnPressed.connect(self._on_username_enter)
        right_layout.addWidget(user_lbl)
        right_layout.addWidget(self.username_input)

        pass_lbl = QLabel("PASSWORD")
        pass_lbl.setObjectName("sectionLabel")
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.Password)
        self.password_input.setPlaceholderText("Enter password")
        self.password_input.setMinimumHeight(34)
        self.password_input.returnPressed.connect(self.attempt_login)
        right_layout.addWidget(pass_lbl)
        right_layout.addWidget(self.password_input)

        self.error_label = QLabel("")
        self.error_label.setObjectName("errorBanner")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        right_layout.addWidget(self.error_label)

        right_layout.addSpacing(4)
        self.login_button = QPushButton("SIGN IN")
        self.login_button.setObjectName("primaryBtn")
        self.login_button.setMinimumHeight(38)
        self.login_button.clicked.connect(self.attempt_login)
        right_layout.addWidget(self.login_button)
        right_layout.addStretch(1)

        card_layout.addWidget(left)
        card_layout.addWidget(right, 1)
        outer.addWidget(card)

    def _on_username_enter(self) -> None:
        if self.password_input.text():
            self.attempt_login()
        else:
            self.password_input.setFocus()

    def reset_form(self) -> None:
        self.username_input.clear()
        self.password_input.clear()
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.username_input.setFocus()

    def attempt_login(self) -> AuthSession | None:
        username = self.username_input.text().strip()
        password = self.password_input.text()

        if not username or not password:
            self._show_error("Please enter both username and password.")
            return None

        session = authenticate(self.conn, username, password)
        if session is None:
            self._show_error("Invalid username or password. Please try again.")
            self.password_input.clear()
            self.password_input.setFocus()
            return None

        self.error_label.setVisible(False)
        self.login_succeeded.emit(session)
        return session

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(True)
