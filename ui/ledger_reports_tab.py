"""Consumables/Water tracking, Debit/Credit Ledger, Monthly PDF/Excel Exports & DB Backup."""

from __future__ import annotations

import calendar
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.auth import AuthSession
from core.db import backup_db
from core.ledger_engine import (
    add_consumable,
    add_ledger_entry,
    adjust_consumable,
    get_monthly_summary,
)
from core.paths import get_exports_dir
from core.pdf_reports import generate_monthly_excel, generate_monthly_pdf
from ui.components import KpiCard


class _AddConsumableDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Consumable Item")
        self.setMinimumWidth(340)

        layout = QFormLayout(self)
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g. Mineral Water 1L")
        self.unit_input = QLineEdit("bottles")
        self.qty_spin = QSpinBox()
        self.qty_spin.setRange(0, 100000)
        self.price_spin = QDoubleSpinBox()
        self.price_spin.setRange(0.0, 10000.0)
        self.price_spin.setDecimals(2)
        self.price_spin.setPrefix("₹")

        layout.addRow("Name*:", self.name_input)
        layout.addRow("Unit:", self.unit_input)
        layout.addRow("Initial Qty:", self.qty_spin)
        layout.addRow("Unit Price:", self.price_spin)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class LedgerReportsTab(QWidget):
    """Consumables (Cashier & Admin) + Ledger, Monthly Statements & Backup (Admin Only)."""

    data_changed = pyqtSignal()

    def __init__(
        self,
        conn: sqlite3.Connection,
        session: AuthSession,
        db_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conn = conn
        self.session = session
        self.db_path = db_path
        self._consumables: list[dict[str, Any]] = []

        self._build_ui()
        self.refresh_data()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        container = QWidget()
        root = QVBoxLayout(container)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        self.status_banner = QLabel("")
        self.status_banner.setObjectName("infoBanner")
        self.status_banner.setWordWrap(True)
        self.status_banner.setVisible(False)
        root.addWidget(self.status_banner)

        # 1. Consumables & Water Balance Panel (Cashier & Admin)
        cons_box = QGroupBox("Consumables & Water Balance")
        cons_layout = QVBoxLayout(cons_box)
        cons_layout.setSpacing(6)

        cons_top = QHBoxLayout()
        self.cons_qty_spin = QSpinBox()
        self.cons_qty_spin.setRange(1, 5000)
        self.cons_qty_spin.setPrefix("Qty: ")
        self.cons_amount_spin = QDoubleSpinBox()
        self.cons_amount_spin.setRange(0.0, 500000.0)
        self.cons_amount_spin.setDecimals(2)
        self.cons_amount_spin.setPrefix("₹")
        self.cons_reason_input = QLineEdit()
        self.cons_reason_input.setPlaceholderText("Reason (e.g. Counter water sales / Wholesale crates)")

        self.cons_sale_btn = QPushButton("Log Sale (-)")
        self.cons_sale_btn.setObjectName("primaryBtn")
        self.cons_sale_btn.clicked.connect(lambda: self._adjust_selected_consumable(is_sale=True))

        self.cons_restock_btn = QPushButton("Log Restock (+)")
        self.cons_restock_btn.setObjectName("successBtn")
        self.cons_restock_btn.clicked.connect(lambda: self._adjust_selected_consumable(is_sale=False))

        self.add_consumable_btn = QPushButton("Add Consumable")
        self.add_consumable_btn.clicked.connect(self._open_add_consumable_dialog)
        self.add_consumable_btn.setVisible(self.session.is_admin)

        cons_top.addWidget(self.cons_qty_spin)
        cons_top.addWidget(self.cons_amount_spin)
        cons_top.addWidget(self.cons_reason_input, 1)
        cons_top.addWidget(self.cons_sale_btn)
        cons_top.addWidget(self.cons_restock_btn)
        cons_top.addWidget(self.add_consumable_btn)
        cons_layout.addLayout(cons_top)

        self.consumables_table = QTableWidget(0, 4)
        self.consumables_table.setHorizontalHeaderLabels(
            ["Consumable", "Unit", "Remaining Qty", "Unit Price (₹)"]
        )
        self.consumables_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.consumables_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.consumables_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.consumables_table.setAlternatingRowColors(True)
        self.consumables_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.consumables_table.verticalHeader().setVisible(False)
        self.consumables_table.setMinimumHeight(130)
        self.consumables_table.setMaximumHeight(190)
        cons_layout.addWidget(self.consumables_table)
        root.addWidget(cons_box)

        # 2. Monthly Statements & Backup Panel (Admin Only)
        self.reports_panel = QGroupBox("Monthly Statements & Database Backup (Admin Only)")
        rep_layout = QVBoxLayout(self.reports_panel)
        rep_layout.setSpacing(8)

        now = datetime.now(timezone.utc)
        picker_row = QHBoxLayout()
        picker_row.addWidget(QLabel("Year:"))
        self.year_spin = QSpinBox()
        self.year_spin.setRange(2020, 2100)
        self.year_spin.setValue(now.year)
        self.year_spin.valueChanged.connect(self._refresh_monthly_cards)

        picker_row.addWidget(self.year_spin)
        picker_row.addWidget(QLabel("Month:"))
        self.month_combo = QComboBox()
        for m in range(1, 13):
            self.month_combo.addItem(calendar.month_name[m], m)
        self.month_combo.setCurrentIndex(now.month - 1)
        self.month_combo.currentIndexChanged.connect(self._refresh_monthly_cards)
        picker_row.addWidget(self.month_combo)

        self.gen_pdf_btn = QPushButton("Generate Monthly Master PDF")
        self.gen_pdf_btn.setObjectName("primaryBtn")
        self.gen_pdf_btn.clicked.connect(self.export_monthly_pdf)

        self.gen_excel_btn = QPushButton("Export Monthly Excel")
        self.gen_excel_btn.setObjectName("successBtn")
        self.gen_excel_btn.clicked.connect(self.export_monthly_excel)

        self.open_exports_btn = QPushButton("Open Exports Folder")
        self.open_exports_btn.clicked.connect(self.open_exports_folder)

        self.backup_db_btn = QPushButton("Backup Database Now")
        self.backup_db_btn.clicked.connect(self.run_backup_now)

        picker_row.addStretch(1)
        picker_row.addWidget(self.gen_pdf_btn)
        picker_row.addWidget(self.gen_excel_btn)
        picker_row.addWidget(self.open_exports_btn)
        picker_row.addWidget(self.backup_db_btn)
        rep_layout.addLayout(picker_row)

        cards_grid = QGridLayout()
        cards_grid.setSpacing(8)
        self.kpi_sales = KpiCard("Total Liquor Sales", "₹0.00", "Active sales", hero=True)
        self.kpi_ksbcl = KpiCard("KSBCL Debits", "₹0.00", "Wholesale indents")
        self.kpi_expenses = KpiCard("Other Expenses", "₹0.00", "Operating debits")
        self.kpi_net = KpiCard("Net Balance", "₹0.00", "Credits - Debits")

        self.card_sales_val = (self.kpi_sales, self.kpi_sales.value_label)
        self.card_ksbcl_val = (self.kpi_ksbcl, self.kpi_ksbcl.value_label)
        self.card_expenses_val = (self.kpi_expenses, self.kpi_expenses.value_label)
        self.card_net_val = (self.kpi_net, self.kpi_net.value_label)

        cards_grid.addWidget(self.kpi_sales, 0, 0)
        cards_grid.addWidget(self.kpi_ksbcl, 0, 1)
        cards_grid.addWidget(self.kpi_expenses, 0, 2)
        cards_grid.addWidget(self.kpi_net, 0, 3)
        rep_layout.addLayout(cards_grid)

        self.reports_panel.setVisible(self.session.is_admin)
        root.addWidget(self.reports_panel)

        # 3. Debit / Credit Ledger Panel (Admin Only)
        self.ledger_panel = QGroupBox("Debit / Credit Ledger (Admin Only)")
        led_layout = QVBoxLayout(self.ledger_panel)
        led_layout.setSpacing(6)

        form_row = QHBoxLayout()
        self.entry_type_combo = QComboBox()
        self.entry_type_combo.addItems(["debit", "credit"])
        self.category_input = QLineEdit()
        self.category_input.setPlaceholderText("Category (e.g. electricity, rent, misc)")
        self.ledger_mode_combo = QComboBox()
        self.ledger_mode_combo.addItems(["cash", "upi", "bank", "card"])
        self.ledger_amount_spin = QDoubleSpinBox()
        self.ledger_amount_spin.setRange(0.01, 10000000.0)
        self.ledger_amount_spin.setDecimals(2)
        self.ledger_amount_spin.setPrefix("₹")
        self.ledger_desc_input = QLineEdit()
        self.ledger_desc_input.setPlaceholderText("Description...")

        self.add_ledger_btn = QPushButton("Add Entry")
        self.add_ledger_btn.setObjectName("primaryBtn")
        self.add_ledger_btn.clicked.connect(self.handle_add_ledger_entry)

        form_row.addWidget(self.entry_type_combo)
        form_row.addWidget(self.category_input, 1)
        form_row.addWidget(self.ledger_mode_combo)
        form_row.addWidget(self.ledger_amount_spin)
        form_row.addWidget(self.ledger_desc_input, 2)
        form_row.addWidget(self.add_ledger_btn)
        led_layout.addLayout(form_row)

        self.ledger_table = QTableWidget(0, 6)
        self.ledger_table.setHorizontalHeaderLabels(
            ["DATE", "TYPE", "CATEGORY", "MODE", "AMOUNT (₹)", "DESCRIPTION"]
        )
        self.ledger_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.ledger_table.setAlternatingRowColors(True)
        self.ledger_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.ledger_table.verticalHeader().setVisible(False)
        self.ledger_table.verticalHeader().setDefaultSectionSize(32)
        self.ledger_table.setMinimumHeight(160)
        led_layout.addWidget(self.ledger_table)

        self.ledger_panel.setVisible(self.session.is_admin)
        root.addWidget(self.ledger_panel)

        root.addStretch(1)
        scroll.setWidget(container)
        outer.addWidget(scroll)

    def _make_metric_card(self, title: str, value: str) -> tuple[QFrame, QLabel]:
        frame = QFrame()
        frame.setObjectName("metricCard")
        v = QVBoxLayout(frame)
        v.setContentsMargins(8, 6, 8, 6)
        lbl_title = QLabel(title)
        lbl_title.setObjectName("metricTitle")
        lbl_val = QLabel(value)
        lbl_val.setObjectName("metricValue")
        v.addWidget(lbl_title)
        v.addWidget(lbl_val)
        return frame, lbl_val

    def _set_status(self, message: str, kind: str = "info") -> None:
        obj_map = {"info": "infoBanner", "success": "successBanner", "error": "errorBanner"}
        self.status_banner.setObjectName(obj_map.get(kind, "infoBanner"))
        self.status_banner.style().unpolish(self.status_banner)
        self.status_banner.style().polish(self.status_banner)
        self.status_banner.setText(message)
        self.status_banner.setVisible(bool(message))

    def refresh_data(self) -> None:
        self._refresh_consumables()
        if self.session.is_admin:
            self._refresh_monthly_cards()
            self._refresh_ledger_table()

    def _refresh_consumables(self) -> None:
        rows = self.conn.execute(
            "SELECT id, name, unit, current_qty, unit_price FROM consumables ORDER BY name ASC;"
        ).fetchall()
        self._consumables = [dict(r) for r in rows]
        self.consumables_table.setRowCount(len(self._consumables))
        for r_idx, c in enumerate(self._consumables):
            vals = [
                str(c["name"]),
                str(c["unit"]),
                str(c["current_qty"]),
                f"₹{float(c['unit_price']):,.2f}",
            ]
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, int(c["id"]))
                self.consumables_table.setItem(r_idx, c_idx, item)

    def _open_add_consumable_dialog(self) -> None:
        dlg = _AddConsumableDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return
        try:
            cid = add_consumable(
                self.conn,
                self.session,
                name=dlg.name_input.text().strip(),
                unit=dlg.unit_input.text().strip() or "bottles",
                initial_qty=dlg.qty_spin.value(),
                unit_price=dlg.price_spin.value(),
            )
        except Exception as exc:
            self._set_status(str(exc), "error")
            return
        self.refresh_data()
        self._set_status(f"Added consumable #{cid}.", "success")
        self.data_changed.emit()

    def _adjust_selected_consumable(self, *, is_sale: bool) -> None:
        rows = self.consumables_table.selectionModel().selectedRows()
        if not rows:
            self._set_status("Select a consumable row first.", "error")
            return
        idx = rows[0].row()
        c = self._consumables[idx]
        qty = self.cons_qty_spin.value()
        delta = -qty if is_sale else qty
        reason = self.cons_reason_input.text().strip() or ("Counter sale" if is_sale else "Restock")
        amount = self.cons_amount_spin.value()
        try:
            res = adjust_consumable(self.conn, self.session, int(c["id"]), delta, reason, amount=amount)
        except Exception as exc:
            self._set_status(str(exc), "error")
            return

        self.cons_reason_input.clear()
        self.refresh_data()
        self._set_status(
            f"Updated {res['name']}: remaining {res['current_qty']} {res['unit']}.", "success"
        )
        self.data_changed.emit()

    def _refresh_monthly_cards(self) -> None:
        year = self.year_spin.value()
        month = int(self.month_combo.currentData())
        summary = get_monthly_summary(self.conn, year, month)
        self.card_sales_val[1].setText(f"₹{summary['sales_by_mode']['total_sales']:,.2f}")
        self.card_ksbcl_val[1].setText(f"₹{summary['ksbcl_purchases']:,.2f}")
        self.card_expenses_val[1].setText(f"₹{summary['operating_expenses']:,.2f}")
        net = summary["net_balance"]
        self.card_net_val[1].setText(f"{'-' if net < 0 else ''}₹{abs(net):,.2f}")

    def _refresh_ledger_table(self) -> None:
        rows = self.conn.execute(
            """
            SELECT entry_date, entry_type, category, payment_mode, amount, description
            FROM ledger_entries
            ORDER BY id DESC
            LIMIT 50;
            """
        ).fetchall()
        self.ledger_table.setRowCount(len(rows))
        for r_idx, row in enumerate(rows):
            vals = [
                str(row["entry_date"])[:10],
                str(row["entry_type"]).upper(),
                str(row["category"]),
                str(row["payment_mode"] or "—"),
                f"₹{float(row['amount']):,.2f}",
                str(row["description"] or ""),
            ]
            for c_idx, val in enumerate(vals):
                self.ledger_table.setItem(r_idx, c_idx, QTableWidgetItem(val))

    def handle_add_ledger_entry(self) -> int | None:
        try:
            entry_id = add_ledger_entry(
                self.conn,
                self.session,
                entry_type=self.entry_type_combo.currentText(),
                category=self.category_input.text().strip(),
                amount=self.ledger_amount_spin.value(),
                payment_mode=self.ledger_mode_combo.currentText(),
                description=self.ledger_desc_input.text().strip(),
            )
        except Exception as exc:
            self._set_status(str(exc), "error")
            return None

        self.category_input.clear()
        self.ledger_desc_input.clear()
        self.refresh_data()
        self._set_status(f"Recorded ledger entry #{entry_id}.", "success")
        self.data_changed.emit()
        return entry_id

    def export_monthly_pdf(self) -> Path | None:
        try:
            out = generate_monthly_pdf(
                self.conn,
                self.year_spin.value(),
                int(self.month_combo.currentData()),
            )
        except Exception as exc:
            self._set_status(f"PDF export failed: {exc}", "error")
            return None
        self._set_status(f"Monthly Master PDF saved: {out}", "success")
        return out

    def export_monthly_excel(self) -> Path | None:
        try:
            out = generate_monthly_excel(
                self.conn,
                self.year_spin.value(),
                int(self.month_combo.currentData()),
            )
        except Exception as exc:
            self._set_status(f"Excel export failed: {exc}", "error")
            return None
        self._set_status(f"Monthly Excel saved: {out}", "success")
        return out

    def open_exports_folder(self) -> None:
        exports_dir = get_exports_dir()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(exports_dir)))

    def run_backup_now(self) -> Path | None:
        try:
            backup_path = backup_db(self.db_path)
        except Exception as exc:
            self._set_status(f"Backup failed: {exc}", "error")
            return None
        self._set_status(f"Database backup created: {backup_path}", "success")
        return backup_path
