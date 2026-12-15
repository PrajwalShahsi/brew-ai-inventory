"""Lightweight Portwell Editorial custom PyQt5 widgets (zero shadows, zero animations)."""

from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImage,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget


def _paint_bottle_glass(painter: QPainter, size: float, dark_bg: bool = False) -> None:
    """Paint the Portwell geometric Liquor Bottle & Rocks Glass vector emblem."""
    painter.setRenderHint(QPainter.Antialiasing, True)
    s = float(size)
    inset = max(1.0, s * 0.03)
    radius = max(2.5, s * 0.09)

    # Crisp bordered badge background
    bg_color = QColor("#102847") if dark_bg else QColor("#F5F2EA")
    border_color = QColor("#ECE7DC") if dark_bg else QColor("#2B3B4E")
    bottle_color = QColor("#F5F2EA") if dark_bg else QColor("#16355D")
    glass_stroke = QColor("#F5F2EA") if dark_bg else QColor("#16355D")
    accent_red = QColor("#A83224")
    accent_olive = QColor("#586332")
    glint_color = QColor("#16355D") if dark_bg else QColor("#F5F2EA")

    border_w = max(1.2, s * 0.035)
    painter.setPen(QPen(border_color, border_w))
    painter.setBrush(bg_color)
    painter.drawRoundedRect(
        QRectF(inset, inset, s - 2 * inset, s - 2 * inset),
        radius,
        radius,
    )

    # Subtle architectural baseline rule
    base_y = s * 0.84
    painter.setPen(QPen(border_color, max(1.0, s * 0.025)))
    painter.drawLine(QPointF(s * 0.14, base_y), QPointF(s * 0.86, base_y))

    # --- Left: Geometric Liquor Bottle ---
    # Cap / Cork
    painter.setPen(Qt.NoPen)
    painter.setBrush(accent_red)
    painter.drawRoundedRect(QRectF(s * 0.27, s * 0.12, s * 0.14, s * 0.055), s * 0.015, s * 0.015)

    # Neck
    painter.setBrush(bottle_color)
    painter.drawRect(QRectF(s * 0.285, s * 0.17, s * 0.11, s * 0.15))

    # Terracotta neck foil band
    painter.setBrush(accent_red)
    painter.drawRect(QRectF(s * 0.285, s * 0.22, s * 0.11, s * 0.045))

    # Shoulders (trapezoid)
    shoulders = QPolygonF(
        [
            QPointF(s * 0.285, s * 0.315),
            QPointF(s * 0.395, s * 0.315),
            QPointF(s * 0.47, s * 0.415),
            QPointF(s * 0.21, s * 0.415),
        ]
    )
    painter.setBrush(bottle_color)
    painter.drawPolygon(shoulders)

    # Bottle main body
    painter.drawRoundedRect(QRectF(s * 0.21, s * 0.405, s * 0.26, s * 0.425), s * 0.02, s * 0.02)

    # Terracotta bottle label + warm paper stripe
    painter.setBrush(accent_red)
    painter.drawRect(QRectF(s * 0.23, s * 0.51, s * 0.22, s * 0.18))
    painter.setBrush(glint_color)
    painter.drawRect(QRectF(s * 0.255, s * 0.56, s * 0.17, s * 0.032))
    painter.drawRect(QRectF(s * 0.28, s * 0.618, s * 0.12, s * 0.025))

    # --- Right: Geometric Rocks / Whisky Glass ---
    gx_top_l, gx_top_r = s * 0.54, s * 0.83
    gx_bot_l, gx_bot_r = s * 0.575, s * 0.795
    gy_top, gy_bot = s * 0.48, s * 0.83
    gy_liq = s * 0.625

    # Liquid pour (Olive Moss base + Terracotta Amber upper band)
    liq_t = (gy_liq - gy_top) / (gy_bot - gy_top)
    lx_l = gx_top_l + (gx_bot_l - gx_top_l) * liq_t
    lx_r = gx_top_r + (gx_bot_r - gx_top_r) * liq_t

    liq_poly = QPolygonF(
        [
            QPointF(lx_l + s * 0.015, gy_liq),
            QPointF(lx_r - s * 0.015, gy_liq),
            QPointF(gx_bot_r - s * 0.015, gy_bot - s * 0.035),
            QPointF(gx_bot_l + s * 0.015, gy_bot - s * 0.035),
        ]
    )
    painter.setPen(Qt.NoPen)
    painter.setBrush(accent_olive)
    painter.drawPolygon(liq_poly)

    # Upper amber/terracotta pour crest
    crest_h = s * 0.055
    crest_t = (gy_liq + crest_h - gy_top) / (gy_bot - gy_top)
    cx_l = gx_top_l + (gx_bot_l - gx_top_l) * crest_t
    cx_r = gx_top_r + (gx_bot_r - gx_top_r) * crest_t
    crest_poly = QPolygonF(
        [
            QPointF(lx_l + s * 0.015, gy_liq),
            QPointF(lx_r - s * 0.015, gy_liq),
            QPointF(cx_r - s * 0.015, gy_liq + crest_h),
            QPointF(cx_l + s * 0.015, gy_liq + crest_h),
        ]
    )
    painter.setBrush(accent_red)
    painter.drawPolygon(crest_poly)

    # Geometric ice-cube square inside the pour
    painter.setBrush(QColor("#F5F2EA"))
    painter.drawRect(QRectF(s * 0.645, s * 0.655, s * 0.08, s * 0.08))

    # Crisp glass outline + thick heavy base
    glass_poly = QPolygonF(
        [
            QPointF(gx_top_l, gy_top),
            QPointF(gx_top_r, gy_top),
            QPointF(gx_bot_r, gy_bot),
            QPointF(gx_bot_l, gy_bot),
        ]
    )
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(glass_stroke, max(1.4, s * 0.038), Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin))
    painter.drawPolygon(glass_poly)
    painter.drawLine(
        QPointF(gx_bot_l + s * 0.005, gy_bot - s * 0.04),
        QPointF(gx_bot_r - s * 0.005, gy_bot - s * 0.04),
    )


class BottleGlassLogoWidget(QWidget):
    """Pure QPainter geometric Liquor Bottle & Rocks Glass logo badge (zero external assets)."""

    def __init__(self, size: int = 44, dark_bg: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = max(24, int(size))
        self._dark_bg = bool(dark_bg)
        self.setFixedSize(self._size, self._size)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        _paint_bottle_glass(painter, float(self._size), dark_bg=self._dark_bg)
        painter.end()


def render_bottle_glass_image(size: int = 128, dark_bg: bool = False) -> QImage:
    """Render the Bottle & Glass vector emblem into an ARGB32 QImage."""
    dim = max(16, int(size))
    img = QImage(dim, dim, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    painter = QPainter(img)
    _paint_bottle_glass(painter, float(dim), dark_bg=dark_bg)
    painter.end()
    return img


def create_bottle_glass_icon(size: int = 64, dark_bg: bool = False) -> QIcon:
    """Create a multi-resolution QIcon for window/taskbar branding."""
    icon = QIcon()
    for dim in sorted({32, 48, max(16, int(size))}):
        pix = QPixmap.fromImage(render_bottle_glass_image(dim, dark_bg=dark_bg))
        icon.addPixmap(pix)
    return icon


def save_logo_png(path: Path | str, size: int = 128, dark_bg: bool = False) -> Path:
    """Render and persist the Bottle & Glass emblem as a crisp PNG file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    img = render_bottle_glass_image(size=size, dark_bg=dark_bg)
    if not img.save(str(target), "PNG"):
        raise OSError(f"Failed to save logo PNG to {target}")
    return target


class BrandEmblemWidget(QWidget):
    """Minimal 3-shape geometric emblem (circle #F5F2EA, triangle #A83224, block #586332)."""

    def __init__(self, size: int = 36, dark_bg: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = max(20, int(size))
        self._dark_bg = bool(dark_bg)
        self.setFixedSize(self._size, self._size)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        s = float(self._size)
        # Optional Navy square backdrop when placed on light paper sidebar
        if not self._dark_bg:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#16355D"))
            painter.drawRoundedRect(QRectF(0, 0, s, s), 3.0, 3.0)

        pad = s * 0.14
        inner = s - 2 * pad

        # 1. Warm paper circle (top-left)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#F5F2EA"))
        painter.drawEllipse(QRectF(pad, pad, inner * 0.44, inner * 0.44))

        # 2. Terracotta Red triangle (bottom-left)
        tri = QPolygonF(
            [
                QPointF(pad, s - pad),
                QPointF(pad + inner * 0.50, s - pad),
                QPointF(pad + inner * 0.25, pad + inner * 0.48),
            ]
        )
        painter.setBrush(QColor("#A83224"))
        painter.drawPolygon(tri)

        # 3. Olive Moss vertical architectural block (right)
        painter.setBrush(QColor("#586332"))
        painter.drawRect(QRectF(pad + inner * 0.58, pad, inner * 0.40, inner))
        painter.end()


class StatusPillLabel(QLabel):
    """Sharp 3px-radius muted editorial print badge (no neon)."""

    _STYLES: dict[str, tuple[str, str, str]] = {
        "success": ("#DCE0CB", "#586332", "#363E1D"),
        "danger": ("#EED6D1", "#A83224", "#7A2016"),
        "warning": ("#E8DFC8", "#8C6A24", "#5C4414"),
        "info": ("#D9E0E8", "#16355D", "#16355D"),
        "neutral": ("#ECE7DC", "#2B3B4E", "#162334"),
    }

    def __init__(
        self,
        text: str,
        variant: str = "neutral",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self._variant = variant
        self.setAlignment(Qt.AlignCenter)
        self.set_variant(variant, text)

    def set_variant(self, variant: str, text: str | None = None) -> None:
        self._variant = variant if variant in self._STYLES else "neutral"
        bg, border, fg = self._STYLES[self._variant]
        if text is not None:
            self.setText(text)
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {border}; "
            "border-radius: 3px; padding: 3px 8px; font-size: 11px; font-weight: 800; letter-spacing: 0.6px;"
        )


class KpiCard(QFrame):
    """Editorial KPI card with optional Deep Navy hero mode and 3px Terracotta top accent."""

    def __init__(
        self,
        title: str,
        value: str,
        subtitle: str = "",
        *,
        hero: bool = False,
        alert: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._hero = bool(hero)
        self._alert = bool(alert)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(3)

        self.title_label = QLabel(title.upper())
        self.value_label = QLabel(value)
        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setVisible(bool(subtitle))

        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)
        layout.addWidget(self.subtitle_label)

        self._apply_style()

    def _apply_style(self) -> None:
        if self._hero:
            self.setStyleSheet(
                "QFrame { background-color: #16355D; border: 1px solid #16355D; "
                "border-top: 3px solid #A83224; border-radius: 3px; }"
            )
            self.title_label.setStyleSheet(
                "color: #D9E0E8; font-size: 10px; font-weight: 800; letter-spacing: 1px; background: transparent; border: none;"
            )
            self.value_label.setStyleSheet(
                "color: #F5F2EA; font-size: 20px; font-weight: 800; background: transparent; border: none;"
            )
            self.subtitle_label.setStyleSheet(
                "color: #D9E0E8; font-size: 11px; font-weight: 600; background: transparent; border: none;"
            )
        elif self._alert:
            self.setStyleSheet(
                "QFrame { background-color: #EED6D1; border: 1px solid #A83224; "
                "border-top: 3px solid #A83224; border-radius: 3px; }"
            )
            self.title_label.setStyleSheet(
                "color: #7A2016; font-size: 10px; font-weight: 800; letter-spacing: 1px; background: transparent; border: none;"
            )
            self.value_label.setStyleSheet(
                "color: #7A2016; font-size: 19px; font-weight: 800; background: transparent; border: none;"
            )
            self.subtitle_label.setStyleSheet(
                "color: #7A2016; font-size: 11px; font-weight: 600; background: transparent; border: none;"
            )
        else:
            self.setStyleSheet(
                "QFrame { background-color: #ECE7DC; border: 1px solid #2B3B4E; border-radius: 3px; }"
            )
            self.title_label.setStyleSheet(
                "color: #525860; font-size: 10px; font-weight: 800; letter-spacing: 1px; background: transparent; border: none;"
            )
            self.value_label.setStyleSheet(
                "color: #162334; font-size: 19px; font-weight: 800; background: transparent; border: none;"
            )
            self.subtitle_label.setStyleSheet(
                "color: #525860; font-size: 11px; font-weight: 600; background: transparent; border: none;"
            )

    def set_values(
        self,
        value: str,
        subtitle: str | None = None,
        *,
        alert: bool | None = None,
    ) -> None:
        self.value_label.setText(value)
        if subtitle is not None:
            self.subtitle_label.setText(subtitle)
            self.subtitle_label.setVisible(bool(subtitle))
        if alert is not None and not self._hero:
            self._alert = bool(alert)
            self._apply_style()


class PaymentGaugeWidget(QWidget):
    """Custom QPainter 180-degree semi-circular arc gauge for Cash/UPI/Card/Credit mix."""

    _SEGMENTS: tuple[tuple[str, str, str], ...] = (
        ("cash", "CASH", "#16355D"),
        ("upi", "UPI", "#586332"),
        ("card", "CARD", "#A83224"),
        ("credit", "CREDIT", "#8C7A5B"),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._values: dict[str, float] = {"cash": 0.0, "upi": 0.0, "card": 0.0, "credit": 0.0}
        self.setMinimumSize(230, 175)

    def set_breakdown(
        self,
        cash: float = 0.0,
        upi: float = 0.0,
        card: float = 0.0,
        credit: float = 0.0,
    ) -> None:
        self._values = {
            "cash": max(0.0, float(cash)),
            "upi": max(0.0, float(upi)),
            "card": max(0.0, float(card)),
            "credit": max(0.0, float(credit)),
        }
        self.update()

    def get_breakdown(self) -> dict[str, float]:
        return dict(self._values)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        w = self.width()
        h = self.height()
        legend_h = 44
        avail_h = max(60, h - legend_h - 10)
        diam = min(w - 36, avail_h * 2 - 16)
        diam = max(72, diam)
        cx = w / 2.0
        arc_top = 12.0
        rect = QRectF(cx - diam / 2.0, arc_top, diam, diam)

        pen_w = max(12.0, diam * 0.13)

        # Base semi-circular track (#D8D1C2)
        track_pen = QPen(QColor("#D8D1C2"), pen_w, Qt.SolidLine, Qt.FlatCap)
        painter.setPen(track_pen)
        painter.drawArc(rect, 0, 180 * 16)

        total = sum(self._values.values())
        dominant_label = "NO DATA"
        dominant_pct = 0

        if total > 0:
            # Draw left-to-right (180° down to 0°)
            current_angle = 180.0
            best_key = "cash"
            best_val = -1.0
            for key, label, color_hex in self._SEGMENTS:
                val = self._values[key]
                if val > best_val:
                    best_val = val
                    best_key = key
                    dominant_label = label
                if val <= 0:
                    continue
                span = 180.0 * (val / total)
                seg_pen = QPen(QColor(color_hex), pen_w, Qt.SolidLine, Qt.FlatCap)
                painter.setPen(seg_pen)
                painter.drawArc(rect, int(round((current_angle - span) * 16)), int(round(span * 16)))
                current_angle -= span
            dominant_pct = int(round((self._values[best_key] / total) * 100.0))

        # Centered dominant percentage inside arc
        center_y = arc_top + diam * 0.44
        painter.setPen(QColor("#162334"))
        pct_font = QFont("Segoe UI", 16, QFont.Bold)
        painter.setFont(pct_font)
        pct_rect = QRectF(cx - 70, center_y - 24, 140, 26)
        painter.drawText(pct_rect, Qt.AlignCenter, f"{dominant_pct}%" if total > 0 else "—")

        sub_font = QFont("Segoe UI", 8, QFont.Bold)
        painter.setFont(sub_font)
        painter.setPen(QColor("#525860"))
        sub_rect = QRectF(cx - 80, center_y + 2, 160, 16)
        painter.drawText(sub_rect, Qt.AlignCenter, dominant_label)

        # Clean 2x2 legend below the arc
        legend_top = arc_top + diam / 2.0 + 14.0
        col_w = max(90.0, (w - 16.0) / 2.0)
        leg_font = QFont("Segoe UI", 8, QFont.Bold)
        painter.setFont(leg_font)

        for idx, (key, label, color_hex) in enumerate(self._SEGMENTS):
            row_i = idx // 2
            col_i = idx % 2
            x = 10.0 + col_i * col_w
            y = legend_top + row_i * 18.0
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color_hex))
            painter.drawRect(QRectF(x, y + 3, 9, 9))
            painter.setPen(QColor("#162334"))
            val = self._values[key]
            painter.drawText(
                QRectF(x + 14, y, col_w - 16, 16),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"{label}: ₹{val:,.0f}",
            )

        painter.end()


class AiPromptTile(QFrame):
    """Clickable #F5F2EA editorial prompt card with 1px #2B3B4E border and 3px left accent."""

    clicked = pyqtSignal(str)

    def __init__(
        self,
        title: str,
        description: str,
        question: str,
        accent_color: str = "#16355D",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.question = question
        self._accent_color = accent_color
        self.setCursor(Qt.PointingHandCursor)

        self.setStyleSheet(
            f"QFrame {{ background-color: #F5F2EA; border: 1px solid #2B3B4E; "
            f"border-left: 3px solid {accent_color}; border-radius: 3px; }}"
            f"QFrame:hover {{ background-color: #ECE7DC; }}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(2)

        self.title_label = QLabel(title.upper())
        self.title_label.setStyleSheet(
            f"color: {accent_color}; font-size: 11px; font-weight: 800; letter-spacing: 0.7px; "
            "background: transparent; border: none;"
        )
        self.desc_label = QLabel(description)
        self.desc_label.setWordWrap(True)
        self.desc_label.setStyleSheet(
            "color: #525860; font-size: 11px; background: transparent; border: none;"
        )

        layout.addWidget(self.title_label)
        layout.addWidget(self.desc_label)

    def trigger(self) -> None:
        self.clicked.emit(self.question)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.trigger()
        super().mousePressEvent(event)
