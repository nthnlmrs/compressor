"""Dark-mode Fusion theme and QSS stylesheet for SmartCompress."""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #1e1f22;
    color: #e6e6e6;
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}

QToolBar {
    background-color: #26282c;
    border-bottom: 1px solid #35383f;
    spacing: 6px;
    padding: 6px 10px;
}

QGroupBox {
    background-color: #2b2d31;
    border: 1px solid #3a3d45;
    border-radius: 8px;
    margin-top: 12px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: #cbd5e1;
}

QTableView {
    background-color: #1a1b1e;
    alternate-background-color: #202226;
    gridline-color: #2f3238;
    border: 1px solid #35383f;
    border-radius: 6px;
    selection-background-color: #30476e;
    selection-color: #ffffff;
}

QHeaderView::section {
    background-color: #26282c;
    color: #cbd5e1;
    padding: 6px 8px;
    border: none;
    border-right: 1px solid #35383f;
    border-bottom: 1px solid #35383f;
    font-weight: 600;
}

QLineEdit, QComboBox {
    background-color: #1e1f22;
    border: 1px solid #3f434c;
    border-radius: 5px;
    padding: 5px 8px;
    color: #e6e6e6;
}

QLineEdit:focus, QComboBox:focus {
    border: 1px solid #4f8cff;
}

QLineEdit:disabled, QComboBox:disabled {
    background-color: #232529;
    color: #7c828d;
    border-color: #32353c;
}

QComboBox::drop-down {
    border: none;
    width: 22px;
}

QComboBox QAbstractItemView {
    background-color: #26282c;
    border: 1px solid #3f434c;
    selection-background-color: #4f8cff;
    selection-color: #ffffff;
}

QPushButton {
    background-color: #32353c;
    border: 1px solid #454954;
    border-radius: 6px;
    padding: 6px 12px;
    color: #e6e6e6;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #3c4049;
    border-color: #565b69;
}

QPushButton:pressed {
    background-color: #2a2d34;
}

QPushButton:disabled {
    background-color: #25272b;
    color: #6c727d;
    border-color: #32353c;
}

QPushButton[primary="true"] {
    background-color: #4f8cff;
    border: 1px solid #5f97ff;
    color: #ffffff;
    font-weight: 600;
}

QPushButton[primary="true"]:hover {
    background-color: #6198ff;
}

QPushButton[primary="true"]:disabled {
    background-color: #2d4266;
    color: #8fa6c9;
    border-color: #324a72;
}

QPushButton[danger="true"] {
    background-color: #8f2d32;
    border: 1px solid #a83a40;
    color: #ffffff;
    font-weight: 600;
}

QPushButton[danger="true"]:hover {
    background-color: #a8363c;
}

QPushButton[danger="true"]:disabled {
    background-color: #3a2628;
    color: #7c6265;
    border-color: #452d30;
}

QPushButton[segment="true"] {
    background-color: #1e1f22;
    border: 1px solid #454954;
    border-radius: 5px;
    padding: 6px 8px;
    font-weight: 600;
}

QPushButton[segment="true"]:checked {
    background-color: #4f8cff;
    border-color: #6aa0ff;
    color: #ffffff;
}

QPushButton[segment="true"]:disabled {
    background-color: #25272b;
    color: #6c727d;
    border-color: #35383f;
}

QCheckBox, QRadioButton {
    spacing: 6px;
    color: #e6e6e6;
    background: transparent;
}

QCheckBox:disabled, QRadioButton:disabled {
    color: #7c828d;
}

QProgressBar {
    background-color: #1a1b1e;
    border: 1px solid #3a3d45;
    border-radius: 6px;
    text-align: center;
    color: #e6e6e6;
    height: 20px;
}

QProgressBar::chunk {
    background-color: #4f8cff;
    border-radius: 5px;
}

QLabel[badge="on"] {
    background-color: #1b3b2b;
    color: #4ade80;
    border: 1px solid #2b6346;
    border-radius: 10px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}

QLabel[badge="off"] {
    background-color: #25272c;
    color: #7e8591;
    border: 1px solid #363942;
    border-radius: 10px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 500;
}

QLabel[lockState="normal"] {
    background-color: #202226;
    color: #93c5fd;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 5px 8px;
    font-size: 12px;
}

QLabel[lockState="transitioning"] {
    background-color: #3d2f14;
    color: #fbbf24;
    border: 1px solid #78551a;
    border-radius: 5px;
    padding: 5px 8px;
    font-size: 12px;
    font-weight: 600;
}

QLabel[warning="true"] {
    background-color: #3b2416;
    color: #fdba74;
    border: 1px solid #7c3f1d;
    border-radius: 5px;
    padding: 6px 8px;
    font-size: 11px;
}

QLabel[banner="true"] {
    color: #4ade80;
    font-weight: 600;
    font-size: 13px;
}

QScrollArea {
    border: none;
    background: transparent;
}

QStatusBar {
    background-color: #26282c;
    border-top: 1px solid #35383f;
    color: #cbd5e1;
}
"""


def apply_dark_theme(app: QApplication) -> None:
    """Apply the dark Fusion palette and custom QSS stylesheet to the QApplication."""
    app.setStyle("Fusion")

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#1e1f22"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#e6e6e6"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#1a1b1e"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#2b2d31"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#2b2d31"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#e6e6e6"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#e6e6e6"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#2b2d31"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#e6e6e6"))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#4f8cff"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#60a5fa"))
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.Text,
        QColor("#7c828d"),
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.ButtonText,
        QColor("#7c828d"),
    )
    app.setPalette(palette)
    app.setStyleSheet(_STYLESHEET)
