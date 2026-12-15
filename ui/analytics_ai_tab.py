"""Portwell Editorial Executive Overview — KPI Strip, Matplotlib Charts, Payment Gauge & AI Copilot."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.ai_copilot import BarCopilot
from core.auth import AuthSession
from core.ksbcl_parser import get_pending_shortages
from core.ledger_engine import get_monthly_summary
from core.local_ai import LlamaServerManager
from ui.components import AiPromptTile, KpiCard, PaymentGaugeWidget, StatusPillLabel


class CopilotWorker(QThread):
    """Background worker executing BarCopilot.ask() without blocking the PyQt5 UI."""

    finished_answer = pyqtSignal(dict)
    failed_error = pyqtSignal(str)

    def __init__(
        self,
        copilot: BarCopilot,
        question: str,
        db_path: Path | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.copilot = copilot
        self.question = question
        self.db_path = db_path

    def run(self) -> None:
        try:
            result = self.copilot.ask(self.question, db_path=self.db_path)
            self.finished_answer.emit(result)
        except Exception as exc:
            self.failed_error.emit(str(exc))


class AnalyticsAITab(QWidget):
    """Admin-only Executive Overview & Local AI Bar Assistant in Portwell Editorial Contrast."""

    query_completed = pyqtSignal(dict)

    PROMPT_TILE_SPECS: tuple[tuple[str, str, str, str], ...] = (
        ("Monthly Sales", "Revenue & payment mode breakdown", "Give me the monthly sales summary", "#16355D"),
        ("Top Brands", "Highest-revenue liquor SKUs", "Which brand has the highest sales?", "#A83224"),
        ("Peak Rush Hours", "Busiest bar service windows", "Which hour has the highest sales?", "#586332"),
        ("Reorder & Water Alerts", "Consumables & low stock status", "What is our remaining water balance?", "#16355D"),
    )

    def __init__(
        self,
        conn: sqlite3.Connection,
        session: AuthSession,
        llm_manager: LlamaServerManager,
        db_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conn = conn
        self.session = session
        self.llm_manager = llm_manager
        self.db_path = db_path
        self.copilot = BarCopilot(llm_manager=self.llm_manager, db_path=self.db_path)
        self._worker: CopilotWorker | None = None
        self._last_result: dict[str, Any] | None = None

        self._build_ui()
        self.refresh_charts()
        self.refresh_ai_status()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        container = QWidget()
        root = QVBoxLayout(container)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(10)

        # 1. Top Row: 4 Editorial KPI Cards
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)

        self.kpi_monthly_revenue = KpiCard(
            "Monthly Revenue", "₹0.00", "Active sales this month", hero=True
        )
        self.kpi_today_sales = KpiCard(
            "Today's Sales", "₹0.00", "0 transactions today"
        )
        self.kpi_total_stock = KpiCard(
            "Total Stock", "0 Cases, 0 Btls", "0.0 L available"
        )
        self.kpi_alerts = KpiCard(
            "Voids & Shortages", "0 Alerts", "All clear", alert=False
        )

        kpi_row.addWidget(self.kpi_monthly_revenue, 1)
        kpi_row.addWidget(self.kpi_today_sales, 1)
        kpi_row.addWidget(self.kpi_total_stock, 1)
        kpi_row.addWidget(self.kpi_alerts, 1)
        root.addLayout(kpi_row)

        # 2. Middle Row (2-Column: 62% Charts | 38% Payment Gauge + Peak Hour)
        mid_row = QHBoxLayout()
        mid_row.setSpacing(10)

        charts_card = QFrame()
        charts_card.setObjectName("card")
        charts_layout = QVBoxLayout(charts_card)
        charts_layout.setContentsMargins(10, 8, 10, 8)
        charts_layout.setSpacing(6)

        charts_hdr = QHBoxLayout()
        ch_title = QLabel("BRAND REVENUE & PEAK SALES HOURS")
        ch_title.setObjectName("sectionLabel")
        self.refresh_charts_btn = QPushButton("Refresh Charts")
        self.refresh_charts_btn.setObjectName("primaryBtn")
        self.refresh_charts_btn.clicked.connect(self.refresh_charts)
        charts_hdr.addWidget(ch_title)
        charts_hdr.addStretch(1)
        charts_hdr.addWidget(self.refresh_charts_btn)
        charts_layout.addLayout(charts_hdr)

        canvas_row = QHBoxLayout()
        canvas_row.setSpacing(6)
        self.brand_fig = Figure(figsize=(4.4, 2.35), dpi=96, facecolor="#ECE7DC")
        self.brand_canvas = FigureCanvas(self.brand_fig)
        self.brand_canvas.setMinimumHeight(185)

        self.hours_fig = Figure(figsize=(4.4, 2.35), dpi=96, facecolor="#ECE7DC")
        self.hours_canvas = FigureCanvas(self.hours_fig)
        self.hours_canvas.setMinimumHeight(185)

        canvas_row.addWidget(self.brand_canvas, 1)
        canvas_row.addWidget(self.hours_canvas, 1)
        charts_layout.addLayout(canvas_row)

        gauge_card = QFrame()
        gauge_card.setObjectName("card")
        gauge_layout = QVBoxLayout(gauge_card)
        gauge_layout.setContentsMargins(10, 8, 10, 8)
        gauge_layout.setSpacing(4)

        gauge_title = QLabel("PAYMENT MIX & PEAK HOUR")
        gauge_title.setObjectName("sectionLabel")
        gauge_layout.addWidget(gauge_title)

        self.payment_gauge = PaymentGaugeWidget(parent=gauge_card)
        gauge_layout.addWidget(self.payment_gauge, 1)

        self.peak_hour_label = QLabel("Peak Rush Hour: —")
        self.peak_hour_label.setObjectName("infoBanner")
        gauge_layout.addWidget(self.peak_hour_label)

        mid_row.addWidget(charts_card, 62)
        mid_row.addWidget(gauge_card, 38)
        root.addLayout(mid_row)

        # 3. Bottom Row: Yellappa Bar AI Assistant
        ai_card = QFrame()
        ai_card.setObjectName("card")
        ai_layout = QVBoxLayout(ai_card)
        ai_layout.setContentsMargins(12, 10, 12, 10)
        ai_layout.setSpacing(8)

        ai_hdr = QHBoxLayout()
        ai_title = QLabel("YELLAPPA BAR AI ASSISTANT")
        ai_title.setStyleSheet(
            "color: #16355D; font-size: 12px; font-weight: 800; letter-spacing: 1px; background: transparent;"
        )
        self.ai_mode_pill = StatusPillLabel("FALLBACK MODE", variant="neutral", parent=ai_card)
        self.ai_status_label = QLabel("Idle / Unloaded")
        self.ai_status_label.setStyleSheet("color: #525860; font-size: 11px; font-weight: 700; background: transparent;")

        self.toggle_sql_btn = QPushButton("Show SQL")
        self.toggle_sql_btn.setCheckable(True)
        self.toggle_sql_btn.toggled.connect(self._on_toggle_sql)

        self.unload_ai_btn = QPushButton("Unload AI (Free RAM)")
        self.unload_ai_btn.setObjectName("dangerBtn")
        self.unload_ai_btn.clicked.connect(self.handle_unload_ai)

        ai_hdr.addWidget(ai_title)
        ai_hdr.addWidget(self.ai_mode_pill)
        ai_hdr.addWidget(self.ai_status_label, 1)
        ai_hdr.addWidget(self.toggle_sql_btn)
        ai_hdr.addWidget(self.unload_ai_btn)
        ai_layout.addLayout(ai_hdr)

        # 4 Clickable Editorial Prompt Tiles
        tiles_grid = QGridLayout()
        tiles_grid.setSpacing(8)
        self.prompt_tiles: list[AiPromptTile] = []
        for idx, (t_title, t_desc, t_q, accent) in enumerate(self.PROMPT_TILE_SPECS):
            tile = AiPromptTile(t_title, t_desc, t_q, accent_color=accent, parent=ai_card)
            tile.clicked.connect(self.ask_question)
            self.prompt_tiles.append(tile)
            tiles_grid.addWidget(tile, 0, idx)
        ai_layout.addLayout(tiles_grid)

        self.chat_display = QTextEdit()
        self.chat_display.setReadOnly(True)
        self.chat_display.setMinimumHeight(130)
        self.chat_display.setPlaceholderText(
            "Ask about monthly revenue, top-selling brands, peak rush hours, low stock, or water balances..."
        )
        ai_layout.addWidget(self.chat_display)

        self.sql_preview = QPlainTextEdit()
        self.sql_preview.setReadOnly(True)
        self.sql_preview.setMaximumHeight(72)
        self.sql_preview.setVisible(False)
        ai_layout.addWidget(self.sql_preview)

        input_row = QHBoxLayout()
        self.question_input = QLineEdit()
        self.question_input.setPlaceholderText("Ask your bar assistant...")
        self.question_input.returnPressed.connect(lambda: self.ask_question())

        self.ask_btn = QPushButton("Ask")
        self.ask_btn.setObjectName("primaryBtn")
        self.ask_btn.setMinimumWidth(90)
        self.ask_btn.clicked.connect(lambda: self.ask_question())

        input_row.addWidget(self.question_input, 1)
        input_row.addWidget(self.ask_btn)
        ai_layout.addLayout(input_row)

        root.addWidget(ai_card)

        scroll.setWidget(container)
        outer.addWidget(scroll)

    def _refresh_kpis_and_gauge(self) -> None:
        now = datetime.now(timezone.utc)
        summary = get_monthly_summary(self.conn, now.year, now.month)
        sbm = summary["sales_by_mode"]

        # 1. Monthly Revenue Hero KPI
        month_txns = self.conn.execute(
            "SELECT COUNT(*) FROM sales WHERE substr(sold_at, 1, 7) = ? AND status = 'active';",
            (summary["month_prefix"],),
        ).fetchone()[0]
        self.kpi_monthly_revenue.set_values(
            f"₹{sbm['total_sales']:,.2f}",
            f"{summary['month_label']} • {month_txns} active bills",
        )

        # 2. Today's Sales KPI
        today_row = self.conn.execute(
            """
            SELECT COUNT(*) AS cnt, ROUND(COALESCE(SUM(total_amount), 0), 2) AS rev
            FROM sales
            WHERE substr(sold_at, 1, 10) = strftime('%Y-%m-%d', 'now')
              AND status = 'active';
            """
        ).fetchone()
        self.kpi_today_sales.set_values(
            f"₹{float(today_row['rev']):,.2f}",
            f"{int(today_row['cnt'])} active bills today",
        )

        # 3. Total Stock KPI (Cases/Btls & Liters)
        stock_row = self.conn.execute(
            """
            SELECT
                COALESCE(SUM(sealed_cases), 0) AS total_cases,
                COALESCE(SUM(loose_bottles), 0) AS total_loose,
                COALESCE(SUM(total_available_ml), 0) AS total_ml
            FROM v_sku_stock_summary
            WHERE is_active = 1;
            """
        ).fetchone()
        liters = float(stock_row["total_ml"]) / 1000.0
        self.kpi_total_stock.set_values(
            f"{int(stock_row['total_cases'])} Cases, {int(stock_row['total_loose'])} Btls",
            f"{liters:,.1f} L total shelf volume",
        )

        # 4. Voids & Pending Shortages Alert KPI
        rev_sum = summary["reversals_summary"]
        rev_total = int(rev_sum["void_count"]) + int(rev_sum["replacement_count"])
        short_count = len(get_pending_shortages(self.conn))
        total_alerts = rev_total + short_count
        self.kpi_alerts.set_values(
            f"{total_alerts} Alert" + ("" if total_alerts == 1 else "s"),
            f"{rev_total} voids/swaps • {short_count} KSBCL shortages",
            alert=total_alerts > 0,
        )

        # 5. Payment Gauge
        self.payment_gauge.set_breakdown(
            cash=sbm["cash"],
            upi=sbm["upi"],
            card=sbm["card"],
            credit=sbm["credit"],
        )

    def refresh_charts(self) -> None:
        """Refresh KPIs, Payment Gauge, and Portwell-styled Matplotlib charts."""
        self._refresh_kpis_and_gauge()

        def _style_axes(ax: Any, title: str) -> None:
            ax.set_facecolor("#F5F2EA")
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
            ax.spines["left"].set_color("#2B3B4E")
            ax.spines["bottom"].set_color("#2B3B4E")
            ax.tick_params(colors="#162334", labelsize=8)
            ax.set_title(title, fontsize=9, fontweight="bold", color="#162334", loc="left", pad=6)

        # Chart 1: Top Selling Brands (Deep Navy #16355D)
        self.brand_fig.clear()
        self.brand_fig.patch.set_facecolor("#ECE7DC")
        ax1 = self.brand_fig.add_subplot(111)
        _style_axes(ax1, "TOP SELLING BRANDS (INR)")
        brand_rows = self.conn.execute(
            """
            SELECT brand_name, ROUND(SUM(total_revenue), 2) AS revenue
            FROM v_monthly_brand_sales
            GROUP BY brand_name
            ORDER BY revenue DESC
            LIMIT 6;
            """
        ).fetchall()
        if brand_rows:
            names = [str(r["brand_name"])[:16] for r in reversed(brand_rows)]
            revs = [float(r["revenue"]) for r in reversed(brand_rows)]
            ax1.barh(names, revs, color="#16355D", height=0.6)
            ax1.xaxis.grid(True, linestyle="--", linewidth=0.6, color="#BFB8A8")
            ax1.set_axisbelow(True)
        else:
            ax1.text(0.5, 0.5, "No brand sales yet", ha="center", va="center", color="#525860", fontsize=9)
        self.brand_fig.tight_layout()
        self.brand_canvas.draw()

        # Chart 2: Peak Sales Hours (Terracotta Red #A83224)
        self.hours_fig.clear()
        self.hours_fig.patch.set_facecolor("#ECE7DC")
        ax2 = self.hours_fig.add_subplot(111)
        _style_axes(ax2, "PEAK SALES HOURS (INR)")
        hour_rows = self.conn.execute(
            """
            SELECT hour_of_day, ROUND(SUM(total_revenue), 2) AS revenue, SUM(transaction_count) AS txns
            FROM v_hourly_sales_heatmap
            GROUP BY hour_of_day
            ORDER BY hour_of_day ASC;
            """
        ).fetchall()
        if hour_rows:
            hours = [f"{int(r['hour_of_day']):02d}:00" for r in hour_rows]
            revs = [float(r["revenue"]) for r in hour_rows]
            ax2.bar(hours, revs, color="#A83224", width=0.55)
            ax2.yaxis.grid(True, linestyle="--", linewidth=0.6, color="#BFB8A8")
            ax2.set_axisbelow(True)

            peak = max(hour_rows, key=lambda r: float(r["revenue"]))
            h_int = int(peak["hour_of_day"])
            suffix = "AM" if h_int < 12 else "PM"
            h_12 = 12 if h_int % 12 == 0 else h_int % 12
            self.peak_hour_label.setText(
                f"Peak Rush: {h_12}:00 {suffix} ({h_int:02d}:00) • ₹{float(peak['revenue']):,.2f}"
            )
        else:
            ax2.text(0.5, 0.5, "No hourly sales yet", ha="center", va="center", color="#525860", fontsize=9)
            self.peak_hour_label.setText("Peak Rush Hour: No sales recorded yet")
        self.hours_fig.tight_layout()
        self.hours_canvas.draw()

    def refresh_ai_status(self) -> dict[str, Any]:
        status = self.llm_manager.get_status()
        if status["model_found"]:
            self.ai_mode_pill.set_variant("success", "MODEL READY")
            model_txt = status["model_name"] or "GGUF"
        else:
            self.ai_mode_pill.set_variant("neutral", "FALLBACK MODE")
            model_txt = "Deterministic SQL"
        run_txt = (
            f"Running (idle {status['idle_seconds']}s)" if status["is_running"] else "Idle / Unloaded"
        )
        self.ai_status_label.setText(f"{model_txt} • {run_txt}")
        return status

    def _on_toggle_sql(self, checked: bool) -> None:
        self.sql_preview.setVisible(checked)
        self.toggle_sql_btn.setText("Hide SQL" if checked else "Show SQL")

    def handle_unload_ai(self) -> None:
        self.llm_manager.stop()
        self.refresh_ai_status()
        self.chat_display.append("<i>Local AI process unloaded to free RAM.</i>")

    def ask_question(self, preset_text: str | None = None) -> None:
        question = (preset_text if preset_text is not None else self.question_input.text()).strip()
        if not question:
            return
        if self._worker is not None and self._worker.isRunning():
            return

        if preset_text is None:
            self.question_input.clear()

        self.ask_btn.setEnabled(False)
        self.chat_display.append(f"<b>Owner:</b> {question}")

        self._worker = CopilotWorker(self.copilot, question, self.db_path, parent=self)
        self._worker.finished_answer.connect(self._on_query_finished)
        self._worker.failed_error.connect(self._on_query_failed)
        self._worker.start()

    def _on_query_finished(self, result: dict[str, Any]) -> None:
        self.ask_btn.setEnabled(True)
        self._last_result = result
        mode_badge = "Local LLM" if result.get("mode") == "llm" else "Deterministic SQL"
        self.chat_display.append(f"<b>Assistant ({mode_badge}):</b> {result.get('answer', '')}")
        recs = result.get("recommendations") or []
        if recs:
            rec_html = "".join(f"<li>{r}</li>" for r in recs)
            self.chat_display.append(f"<b>Recommendations:</b><ul>{rec_html}</ul>")
        self.sql_preview.setPlainText(result.get("sql") or "")
        self.refresh_ai_status()
        self.query_completed.emit(result)

    def _on_query_failed(self, err: str) -> None:
        self.ask_btn.setEnabled(True)
        self.chat_display.append(f"<span style='color:#A83224;'><b>Error:</b> {err}</span>")
        self.refresh_ai_status()

    def wait_for_workers(self, timeout_ms: int = 3000) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(timeout_ms)
