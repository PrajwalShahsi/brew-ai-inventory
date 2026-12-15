"""Portwell Editorial Contrast stylesheet — flat 1px architectural UI for 1366x768 & 4 GB RAM."""

from __future__ import annotations

PALETTE = {
    "canvas": "#E3DDD1",
    "surface": "#ECE7DC",
    "elevated": "#F5F2EA",
    "border": "#2B3B4E",
    "divider": "#BFB8A8",
    "ink": "#162334",
    "muted": "#525860",
    "navy": "#16355D",
    "navy_hover": "#102847",
    "terracotta": "#A83224",
    "terracotta_hover": "#8C281C",
    "olive": "#586332",
    "olive_hover": "#464F27",
    "credit": "#8C7A5B",
    "track": "#D8D1C2",
    "badge_success_bg": "#DCE0CB",
    "badge_success_fg": "#363E1D",
    "badge_danger_bg": "#EED6D1",
    "badge_danger_fg": "#7A2016",
    "badge_warning_bg": "#E8DFC8",
    "badge_warning_border": "#8C6A24",
    "badge_warning_fg": "#5C4414",
    "badge_info_bg": "#D9E0E8",
    "badge_info_fg": "#16355D",
}

APP_STYLESHEET = """
QWidget {
    font-family: "Segoe UI", "Ubuntu", "DejaVu Sans", sans-serif;
    font-size: 13px;
    color: #162334;
    background-color: #E3DDD1;
}

QMainWindow, QDialog {
    background-color: #E3DDD1;
}

/* Sidebar */
QFrame#sidebar {
    background-color: #ECE7DC;
    border-right: 1px solid #2B3B4E;
}

QFrame#topHeaderBar {
    background-color: #E3DDD1;
    border-bottom: 1px solid #2B3B4E;
}

QLabel#pageTitle {
    color: #162334;
    font-size: 16px;
    font-weight: 800;
    letter-spacing: 1.2px;
    background: transparent;
}

QLabel#headerDate {
    color: #525860;
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.5px;
    background: transparent;
}

QLabel#brandTitle {
    color: #16355D;
    font-size: 14px;
    font-weight: 800;
    letter-spacing: 1px;
    background: transparent;
}

QLabel#brandSubtitle {
    color: #525860;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.7px;
    background: transparent;
}

QLabel#userBadge {
    color: #162334;
    background-color: #F5F2EA;
    border: 1px solid #2B3B4E;
    border-radius: 3px;
    padding: 8px 10px;
    font-size: 12px;
    font-weight: 700;
}

QPushButton#navButton {
    background-color: transparent;
    color: #162334;
    border: 1px solid transparent;
    border-radius: 3px;
    text-align: left;
    padding: 9px 12px;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.4px;
}

QPushButton#navButton:hover {
    background-color: #DDD6C7;
    border: 1px solid #2B3B4E;
}

QPushButton#navButton:checked {
    background-color: #16355D;
    color: #F5F2EA;
    border: 1px solid #16355D;
    border-left: 3px solid #A83224;
}

QPushButton#logoutButton {
    background-color: #ECE7DC;
    color: #A83224;
    border: 1px solid #A83224;
    border-radius: 3px;
    padding: 7px 12px;
    font-weight: 700;
}

QPushButton#logoutButton:hover {
    background-color: #A83224;
    color: #F5F2EA;
}

/* Editorial Cards & Group Boxes */
QFrame#card, QGroupBox {
    background-color: #ECE7DC;
    border: 1px solid #2B3B4E;
    border-radius: 3px;
}

QGroupBox {
    margin-top: 12px;
    padding: 12px 10px 10px 10px;
    font-size: 11px;
    font-weight: 800;
    letter-spacing: 0.8px;
    color: #16355D;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    background-color: #E3DDD1;
}

QFrame#metricCard {
    background-color: #ECE7DC;
    border: 1px solid #2B3B4E;
    border-left: 3px solid #16355D;
    border-radius: 3px;
    padding: 6px 8px;
}

QFrame#laneCardNavy {
    background-color: #F5F2EA;
    border: 1px solid #2B3B4E;
    border-left: 3px solid #16355D;
    border-radius: 3px;
    padding: 4px 8px;
}

QFrame#laneCardOlive {
    background-color: #F5F2EA;
    border: 1px solid #2B3B4E;
    border-left: 3px solid #586332;
    border-radius: 3px;
    padding: 4px 8px;
}

QLabel#sectionLabel {
    color: #525860;
    font-size: 10px;
    font-weight: 800;
    letter-spacing: 1px;
    background: transparent;
}

QLabel#metricTitle {
    color: #525860;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.8px;
    background: transparent;
}

QLabel#metricValue {
    color: #162334;
    font-size: 17px;
    font-weight: 800;
    background: transparent;
}

/* Inputs */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPlainTextEdit {
    background-color: #F5F2EA;
    color: #162334;
    border: 1px solid #2B3B4E;
    border-radius: 3px;
    padding: 5px 8px;
    min-height: 22px;
}

QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus {
    border: 2px solid #16355D;
    background-color: #FFFFFF;
}

QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
    background-color: #DDD6C7;
    color: #525860;
    border: 1px solid #BFB8A8;
}

QLineEdit#scannerInput {
    background-color: #F5F2EA;
    border: 2px solid #16355D;
    border-left: 4px solid #A83224;
    font-size: 13px;
    font-weight: 700;
    padding: 6px 10px;
}

QComboBox::drop-down {
    border-left: 1px solid #BFB8A8;
    width: 22px;
}

/* Buttons */
QPushButton {
    background-color: #ECE7DC;
    color: #162334;
    border: 1px solid #2B3B4E;
    border-radius: 3px;
    padding: 6px 12px;
    font-weight: 700;
}

QPushButton:hover {
    background-color: #DDD6C7;
}

QPushButton:disabled {
    background-color: #DDD6C7;
    color: #7D8186;
    border: 1px solid #BFB8A8;
}

QPushButton#primaryBtn {
    background-color: #16355D;
    color: #F5F2EA;
    border: 1px solid #16355D;
    padding: 7px 14px;
    font-size: 12px;
    letter-spacing: 0.5px;
}

QPushButton#primaryBtn:hover {
    background-color: #102847;
    border-color: #102847;
}

QPushButton#primaryBtn:disabled {
    background-color: #9CA6B2;
    border-color: #9CA6B2;
    color: #ECE7DC;
}

QPushButton#successBtn {
    background-color: #586332;
    color: #F5F2EA;
    border: 1px solid #586332;
    padding: 7px 14px;
    letter-spacing: 0.4px;
}

QPushButton#successBtn:hover {
    background-color: #464F27;
    border-color: #464F27;
}

QPushButton#successBtn:disabled {
    background-color: #A8AD98;
    border-color: #A8AD98;
    color: #ECE7DC;
}

QPushButton#dangerBtn {
    background-color: #A83224;
    color: #F5F2EA;
    border: 1px solid #A83224;
    padding: 7px 14px;
}

QPushButton#dangerBtn:hover {
    background-color: #8C281C;
    border-color: #8C281C;
}

QPushButton#dangerBtn:disabled {
    background-color: #C99791;
    border-color: #C99791;
    color: #F5F2EA;
}

QPushButton#categoryTabBtn {
    background-color: #ECE7DC;
    color: #162334;
    border: 1px solid #2B3B4E;
    border-radius: 2px;
    padding: 3px 7px;
    font-size: 10px;
    font-weight: 800;
    letter-spacing: 0.5px;
}

QPushButton#categoryTabBtn:hover {
    background-color: #DDD6C7;
}

QPushButton#categoryTabBtn:checked {
    background-color: #16355D;
    color: #F5F2EA;
    border: 1px solid #16355D;
}

QPushButton#pourBtn {
    background-color: #F5F2EA;
    color: #162334;
    border: 1px solid #2B3B4E;
    border-radius: 3px;
    padding: 4px 6px;
    min-height: 34px;
    max-height: 44px;
    font-weight: 700;
}

QPushButton#pourBtn:hover {
    border: 2px solid #16355D;
    background-color: #D9E0E8;
}

QPushButton#pourBtn:checked {
    background-color: #16355D;
    color: #F5F2EA;
    border: 2px solid #A83224;
}

QPushButton#pourBtn:disabled {
    background-color: #DDD6C7;
    color: #7D8186;
    border: 1px solid #BFB8A8;
}

/* Tables */
QTableWidget {
    background-color: #F5F2EA;
    alternate-background-color: #ECE7DC;
    gridline-color: #BFB8A8;
    border: 1px solid #2B3B4E;
    border-radius: 3px;
    selection-background-color: #D9E0E8;
    selection-color: #162334;
}

QTableWidget::item {
    padding: 4px 6px;
}

QHeaderView::section {
    background-color: #16355D;
    color: #F5F2EA;
    padding: 6px 8px;
    border: none;
    border-right: 1px solid #2B3B4E;
    font-weight: 700;
    font-size: 11px;
    letter-spacing: 0.6px;
}

/* Tabs */
QTabWidget::pane {
    border: 1px solid #2B3B4E;
    background-color: #E3DDD1;
    border-radius: 3px;
}

QTabBar::tab {
    background-color: #DDD6C7;
    color: #162334;
    border: 1px solid #2B3B4E;
    border-bottom: none;
    padding: 7px 14px;
    margin-right: 2px;
    border-top-left-radius: 3px;
    border-top-right-radius: 3px;
    font-size: 12px;
    font-weight: 700;
}

QTabBar::tab:selected {
    background-color: #16355D;
    color: #F5F2EA;
}

/* Minimal Flat Scrollbars */
QScrollBar:vertical {
    background: #E3DDD1;
    width: 10px;
    border-left: 1px solid #BFB8A8;
}

QScrollBar::handle:vertical {
    background: #8C887E;
    min-height: 24px;
    border-radius: 2px;
}

QScrollBar::handle:vertical:hover {
    background: #2B3B4E;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

QScrollBar:horizontal {
    background: #E3DDD1;
    height: 10px;
    border-top: 1px solid #BFB8A8;
}

QScrollBar::handle:horizontal {
    background: #8C887E;
    min-width: 24px;
    border-radius: 2px;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}

/* Muted Editorial Status Banners */
QLabel#errorBanner {
    color: #7A2016;
    background-color: #EED6D1;
    border: 1px solid #A83224;
    border-radius: 3px;
    padding: 6px 10px;
    font-weight: 700;
}

QLabel#successBanner {
    color: #363E1D;
    background-color: #DCE0CB;
    border: 1px solid #586332;
    border-radius: 3px;
    padding: 6px 10px;
    font-weight: 700;
}

QLabel#infoBanner {
    color: #16355D;
    background-color: #D9E0E8;
    border: 1px solid #16355D;
    border-radius: 3px;
    padding: 6px 10px;
    font-weight: 700;
}

QLabel#warningBanner {
    color: #5C4414;
    background-color: #E8DFC8;
    border: 1px solid #8C6A24;
    border-radius: 3px;
    padding: 6px 10px;
    font-weight: 700;
}
"""
