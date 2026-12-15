"""Application entry point for Yellappa Bar Desktop."""

from __future__ import annotations

import argparse
from contextlib import closing
import sys

from PyQt5.QtWidgets import QApplication

from core.auth import ensure_default_users
from core.db import get_connection, init_db
from ui.components import create_bottle_glass_icon
from ui.main_window import MainWindow
from ui.styles import APP_STYLESHEET


def main(argv: list[str] | None = None) -> int:
    """Initialize SQLite schema/default accounts and launch the PyQt5 desktop application."""
    raw_argv = list(sys.argv if argv is None else argv)
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--kiosk", action="store_true", help="Launch fullscreen kiosk mode")
    parsed, qt_argv = parser.parse_known_args(raw_argv[1:])

    db_path = init_db()
    with closing(get_connection(db_path)) as bootstrap_conn:
        ensure_default_users(bootstrap_conn)

    app = QApplication([raw_argv[0], *qt_argv])
    app.setApplicationName("Yellappa Bar")
    app.setWindowIcon(create_bottle_glass_icon(64))
    app.setStyleSheet(APP_STYLESHEET)

    window = MainWindow(db_path=db_path)
    if parsed.kiosk:
        window.showFullScreen()
    else:
        window.showMaximized()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
