"""PySide6 application bootstrap for SmartCompress Desktop GUI."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from core.router import build_task
from gui.main_window import MainWindow
from gui.theme import apply_dark_theme


def run_gui(smoke_test: bool = False) -> int:
    """Create the QApplication, apply the dark theme, and show MainWindow."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(sys.argv)
    app.setApplicationName("SmartCompress")

    apply_dark_theme(app)
    window = MainWindow()
    window.show()

    if smoke_test:
        sample_task = build_task(Path(__file__).resolve())
        window.model.add_tasks([sample_task])
        QTimer.singleShot(800, window.close)

    return app.exec()
