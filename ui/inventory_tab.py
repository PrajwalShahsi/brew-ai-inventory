"""Inventory, KSBCL PDF Staged Stock-In (with QThread NL shortage patcher), and Pending Shortages."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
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
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.ai_copilot import parse_shortage_instruction
from core.auth import AuthSession
from core.inventory_engine import (
    KSBCL_DEFAULT_BOTTLES_PER_CASE,
    VALID_CATEGORIES,
    add_sku,
    add_stock,
    format_stock_display,
    get_active_price,
    search_skus,
    set_price,
)
from core.ksbcl_parser import (
    DuplicateInvoiceError,
    InvoiceStateError,
    KsbclParserError,
    apply_shortage_patches,
    commit_staged_invoice,
    get_pending_shortages,
    get_staged_invoice_details,
    resolve_shortage,
    stage_ksbcl_invoice,
)
from core.local_ai import LlamaServerManager
from ui.components import KpiCard


class ShortageParseWorker(QThread):
    """Non-blocking background worker running NL shortage instruction parsing."""

    finished_result = pyqtSignal(dict)
    failed_error = pyqtSignal(str)

    def __init__(
        self,
        instruction: str,
        staged_items: list[dict[str, Any]],
        llm_manager: LlamaServerManager | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.instruction = instruction
        self.staged_items = staged_items
        self.llm_manager = llm_manager

    def run(self) -> None:
        try:
            result = parse_shortage_instruction(
                self.instruction,
                self.staged_items,
                llm_manager=self.llm_manager,
            )
            self.finished_result.emit(result)
        except Exception as exc:
            self.failed_error.emit(str(exc))


class _AddSkuDialog(QDialog):
    """Admin dialog to create a new SKU with optional initial peg and full-bottle prices."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add New Liquor SKU")
        self.setMinimumWidth(380)

        layout = QFormLayout(self)
        self.brand_input = QLineEdit()
        self.brand_input.setPlaceholderText("e.g. Royal Stag Deluxe Whisky")
        self.category_combo = QComboBox()
        self.category_combo.addItems(sorted(VALID_CATEGORIES))
        self.size_spin = QSpinBox()
        self.size_spin.setRange(30, 5000)
        self.size_spin.setValue(750)
        self.size_spin.valueChanged.connect(self._sync_default_bpc)

        self.bpc_spin = QSpinBox()
        self.bpc_spin.setRange(1, 300)
        self.bpc_spin.setValue(KSBCL_DEFAULT_BOTTLES_PER_CASE.get(750, 12))

        self.barcode_input = QLineEdit()
        self.barcode_input.setPlaceholderText("Optional USB barcode")
        self.ksbcl_code_input = QLineEdit()
        self.ksbcl_code_input.setPlaceholderText("Optional KSBCL item code")

        self.peg_price_spin = QDoubleSpinBox()
        self.peg_price_spin.setRange(0.0, 100000.0)
        self.peg_price_spin.setDecimals(2)
        self.peg_price_spin.setPrefix("₹")

        self.full_price_spin = QDoubleSpinBox()
        self.full_price_spin.setRange(0.0, 200000.0)
        self.full_price_spin.setDecimals(2)
        self.full_price_spin.setPrefix("₹")

        layout.addRow("Brand Name*:", self.brand_input)
        layout.addRow("Category:", self.category_combo)
        layout.addRow("Size (ml):", self.size_spin)
        layout.addRow("Bottles / Case:", self.bpc_spin)
        layout.addRow("Barcode:", self.barcode_input)
        layout.addRow("KSBCL Code:", self.ksbcl_code_input)
        layout.addRow("Initial 180ml Price (opt):", self.peg_price_spin)
        layout.addRow("Initial Full Price (opt):", self.full_price_spin)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _sync_default_bpc(self, size_ml: int) -> None:
        if size_ml in KSBCL_DEFAULT_BOTTLES_PER_CASE:
            self.bpc_spin.setValue(KSBCL_DEFAULT_BOTTLES_PER_CASE[size_ml])


class _AddStockDialog(QDialog):
    """Admin dialog to add exact integer sealed cases & loose bottles to a SKU."""

    def __init__(self, brand_label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Add Stock — {brand_label}")
        self.setMinimumWidth(340)

        layout = QFormLayout(self)
        self.cases_spin = QSpinBox()
        self.cases_spin.setRange(0, 10000)
        self.loose_spin = QSpinBox()
        self.loose_spin.setRange(0, 10000)
        self.note_input = QLineEdit()
        self.note_input.setPlaceholderText("e.g. Manual stock top-up")

        layout.addRow("Cases (integer):", self.cases_spin)
        layout.addRow("Loose Bottles (integer):", self.loose_spin)
        layout.addRow("Audit Note:", self.note_input)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class _UpdatePriceDialog(QDialog):
    """Admin-only dialog to append a new versioned selling price to price_history."""

    def __init__(self, brand_label: str, size_ml: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Update Price (Versioned) — {brand_label}")
        self.setMinimumWidth(360)

        layout = QFormLayout(self)
        self.pour_combo = QComboBox()
        pours = [p for p in (30, 60, 90, 180, 375) if p < size_ml] + [size_ml]
        for p in pours:
            label = f"Full Bottle ({p} ml)" if p == size_ml else f"{p} ml"
            self.pour_combo.addItem(label, p)

        self.selling_spin = QDoubleSpinBox()
        self.selling_spin.setRange(0.0, 200000.0)
        self.selling_spin.setDecimals(2)
        self.selling_spin.setPrefix("₹")

        self.cost_spin = QDoubleSpinBox()
        self.cost_spin.setRange(0.0, 200000.0)
        self.cost_spin.setDecimals(2)
        self.cost_spin.setPrefix("₹")

        layout.addRow("Pour Size:", self.pour_combo)
        layout.addRow("New Selling Price:", self.selling_spin)
        layout.addRow("Cost Price (optional):", self.cost_spin)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class InventoryTab(QWidget):
    """Inventory management tab (full write for Admin; read-only Live Stock for Cashier)."""

    data_changed = pyqtSignal()
    shortage_parse_completed = pyqtSignal(dict)

    def __init__(
        self,
        conn: sqlite3.Connection,
        session: AuthSession,
        llm_manager: LlamaServerManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conn = conn
        self.session = session
        self.llm_manager = llm_manager

        self._all_skus: list[dict[str, Any]] = []
        self._filtered_skus: list[dict[str, Any]] = []
        self._staged_invoice_id: int | None = None
        self._staged_invoice: dict[str, Any] | None = None
        self._pending_shortages: list[dict[str, Any]] = []
        self._parse_worker: ShortageParseWorker | None = None

        self._build_ui()
        self.refresh_data()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.sub_tabs = QTabWidget()
        root.addWidget(self.sub_tabs)

        # Sub-tab 1: Live Stock & Pricing (visible to Admin & Cashier; write buttons Admin-only)
        self.stock_subtab = self._build_stock_subtab()
        self.sub_tabs.addTab(self.stock_subtab, "Live Stock & Pricing")

        # Sub-tabs 2 & 3: STRICTLY Admin-only
        self.ksbcl_subtab: QWidget | None = None
        self.shortages_subtab: QWidget | None = None
        if self.session.is_admin:
            self.ksbcl_subtab = self._build_ksbcl_subtab()
            self.sub_tabs.addTab(self.ksbcl_subtab, "KSBCL PDF Stock-In")

            self.shortages_subtab = self._build_shortages_subtab()
            self.sub_tabs.addTab(self.shortages_subtab, "Pending Shortages")

    def _wrap_in_scroll(self, content: QWidget) -> QWidget:
        wrapper = QWidget()
        outer = QVBoxLayout(wrapper)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        return wrapper

    def _build_stock_subtab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # Portwell KPI summary strip
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)
        self.kpi_sku_count = KpiCard("Active SKUs", "0", "Catalog items", hero=True)
        self.kpi_sealed_stock = KpiCard("Sealed Stock", "0 Cases, 0 Btls", "Exact integer shelf count")
        self.kpi_shortages = KpiCard("Pending Shortages", "0 Items", "KSBCL delivery tracker", alert=False)
        kpi_row.addWidget(self.kpi_sku_count, 1)
        kpi_row.addWidget(self.kpi_sealed_stock, 1)
        kpi_row.addWidget(self.kpi_shortages, 1)
        layout.addLayout(kpi_row)

        top_row = QHBoxLayout()
        self.stock_search_input = QLineEdit()
        self.stock_search_input.setPlaceholderText("Search brand, KSBCL code, or barcode...")
        self.stock_search_input.textChanged.connect(self._render_stock_table)

        self.stock_cat_combo = QComboBox()
        self.stock_cat_combo.addItem("All Categories", None)
        for cat in sorted(VALID_CATEGORIES):
            self.stock_cat_combo.addItem(cat, cat)
        self.stock_cat_combo.currentIndexChanged.connect(self._render_stock_table)

        top_row.addWidget(self.stock_search_input, 2)
        top_row.addWidget(self.stock_cat_combo, 1)

        # Admin-only write toolbar
        self.admin_toolbar = QWidget()
        tb_layout = QHBoxLayout(self.admin_toolbar)
        tb_layout.setContentsMargins(0, 0, 0, 0)
        tb_layout.setSpacing(6)

        self.add_sku_btn = QPushButton("Add New SKU")
        self.add_sku_btn.setObjectName("primaryBtn")
        self.add_sku_btn.clicked.connect(self._open_add_sku_dialog)

        self.add_stock_btn = QPushButton("Add Manual Stock")
        self.add_stock_btn.clicked.connect(self._open_add_stock_dialog)

        self.update_price_btn = QPushButton("Update Price (Admin Only)")
        self.update_price_btn.setObjectName("successBtn")
        self.update_price_btn.clicked.connect(self._open_update_price_dialog)

        tb_layout.addWidget(self.add_sku_btn)
        tb_layout.addWidget(self.add_stock_btn)
        tb_layout.addWidget(self.update_price_btn)

        self.admin_toolbar.setVisible(self.session.is_admin)
        top_row.addWidget(self.admin_toolbar)
        layout.addLayout(top_row)

        self.stock_status_label = QLabel("")
        self.stock_status_label.setObjectName("infoBanner")
        self.stock_status_label.setVisible(False)
        layout.addWidget(self.stock_status_label)

        self.stock_table = QTableWidget(0, 8)
        self.stock_table.setHorizontalHeaderLabels(
            ["BRAND", "CATEGORY", "SIZE (ML)", "BARCODE", "SEALED STOCK", "OPEN (ML)", "180ML PRICE", "FULL PRICE"]
        )
        self.stock_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.stock_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.stock_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.stock_table.setAlternatingRowColors(True)
        self.stock_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.stock_table.verticalHeader().setVisible(False)
        self.stock_table.verticalHeader().setDefaultSectionSize(32)
        self.stock_table.setMinimumHeight(200)
        layout.addWidget(self.stock_table, 1)

        return self._wrap_in_scroll(tab)

    def _build_ksbcl_subtab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        header_row = QHBoxLayout()
        self.upload_pdf_btn = QPushButton("Upload KSBCL Bill PDF")
        self.upload_pdf_btn.setObjectName("primaryBtn")
        self.upload_pdf_btn.clicked.connect(self._browse_ksbcl_pdf)

        self.staged_header_label = QLabel("No staged KSBCL invoice loaded yet.")
        self.staged_header_label.setStyleSheet("font-weight: 700; color: #1E293B;")

        header_row.addWidget(self.upload_pdf_btn)
        header_row.addWidget(self.staged_header_label, 1)
        layout.addLayout(header_row)

        self.ksbcl_status_label = QLabel("")
        self.ksbcl_status_label.setObjectName("infoBanner")
        self.ksbcl_status_label.setWordWrap(True)
        self.ksbcl_status_label.setVisible(False)
        layout.addWidget(self.ksbcl_status_label)

        # Pending Verification Table
        self.staging_table = QTableWidget(0, 8)
        self.staging_table.setHorizontalHeaderLabels(
            [
                "Item",
                "Size ML",
                "Billed CBs",
                "Billed Loose",
                "Received CBs",
                "Received Loose",
                "Shortage Btls",
                "Status",
            ]
        )
        self.staging_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.staging_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.staging_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.staging_table.setAlternatingRowColors(True)
        self.staging_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.staging_table.verticalHeader().setVisible(False)
        self.staging_table.setMinimumHeight(180)
        layout.addWidget(self.staging_table, 2)

        # Natural-Language Shortage Box (non-blocking QThread)
        nl_box = QGroupBox("Natural-Language Shortage Note (Local AI + Deterministic Fallback)")
        nl_layout = QHBoxLayout(nl_box)
        self.shortage_note_input = QLineEdit()
        self.shortage_note_input.setPlaceholderText(
            "e.g. 1 case of Royal Stag 750ml didn't come and 2 bottles of Kingfisher 650ml broke"
        )
        self.apply_note_btn = QPushButton("Apply Shortage Note")
        self.apply_note_btn.setObjectName("primaryBtn")
        self.apply_note_btn.clicked.connect(self.apply_shortage_note_async)
        nl_layout.addWidget(self.shortage_note_input, 1)
        nl_layout.addWidget(self.apply_note_btn)
        layout.addWidget(nl_box)

        # Direct manual shortage controls for selected row + Commit button
        manual_row = QHBoxLayout()
        manual_row.addWidget(QLabel("Manual Shortage (Selected Row):"))
        self.manual_missing_cases_spin = QSpinBox()
        self.manual_missing_cases_spin.setRange(0, 500)
        self.manual_missing_cases_spin.setPrefix("Cases: ")
        self.manual_missing_loose_spin = QSpinBox()
        self.manual_missing_loose_spin.setRange(0, 500)
        self.manual_missing_loose_spin.setPrefix("Loose: ")
        self.manual_status_combo = QComboBox()
        self.manual_status_combo.addItems(["pending_delivery", "written_off"])
        self.apply_manual_shortage_btn = QPushButton("Apply Manual")
        self.apply_manual_shortage_btn.clicked.connect(self.apply_manual_shortage)

        self.commit_invoice_btn = QPushButton("Confirm & Add to Stock")
        self.commit_invoice_btn.setObjectName("successBtn")
        self.commit_invoice_btn.setMinimumHeight(36)
        self.commit_invoice_btn.setEnabled(False)
        self.commit_invoice_btn.clicked.connect(self.commit_current_staged_invoice)

        manual_row.addWidget(self.manual_missing_cases_spin)
        manual_row.addWidget(self.manual_missing_loose_spin)
        manual_row.addWidget(self.manual_status_combo)
        manual_row.addWidget(self.apply_manual_shortage_btn)
        manual_row.addStretch(1)
        manual_row.addWidget(self.commit_invoice_btn)
        layout.addLayout(manual_row)

        return self._wrap_in_scroll(tab)

    def _build_shortages_subtab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        self.shortages_status_label = QLabel("")
        self.shortages_status_label.setObjectName("infoBanner")
        self.shortages_status_label.setVisible(False)
        layout.addWidget(self.shortages_status_label)

        self.shortages_table = QTableWidget(0, 7)
        self.shortages_table.setHorizontalHeaderLabels(
            ["Invoice No", "Date", "Brand / Item", "Size ML", "Billed", "Shortage Btls", "Status"]
        )
        self.shortages_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.shortages_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.shortages_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.shortages_table.setAlternatingRowColors(True)
        self.shortages_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.shortages_table.verticalHeader().setVisible(False)
        self.shortages_table.itemSelectionChanged.connect(self._sync_resolve_spins)
        self.shortages_table.setMinimumHeight(180)
        layout.addWidget(self.shortages_table, 1)

        action_row = QHBoxLayout()
        self.arrived_cases_spin = QSpinBox()
        self.arrived_cases_spin.setRange(0, 500)
        self.arrived_cases_spin.setPrefix("Arrived Cases: ")

        self.arrived_loose_spin = QSpinBox()
        self.arrived_loose_spin.setRange(0, 500)
        self.arrived_loose_spin.setPrefix("Arrived Loose: ")

        self.mark_arrived_btn = QPushButton("Mark Arrived")
        self.mark_arrived_btn.setObjectName("successBtn")
        self.mark_arrived_btn.clicked.connect(self.mark_selected_shortage_arrived)

        action_row.addWidget(self.arrived_cases_spin)
        action_row.addWidget(self.arrived_loose_spin)
        action_row.addWidget(self.mark_arrived_btn)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        return self._wrap_in_scroll(tab)

    def _set_banner(self, label: QLabel, message: str, kind: str = "info") -> None:
        obj_map = {"info": "infoBanner", "success": "successBanner", "error": "errorBanner"}
        label.setObjectName(obj_map.get(kind, "infoBanner"))
        label.style().unpolish(label)
        label.style().polish(label)
        label.setText(message)
        label.setVisible(bool(message))

    def refresh_data(self) -> None:
        self._all_skus = search_skus(self.conn, "")
        self._render_stock_table()
        total_cases = sum(int(s["sealed_bottles"]) // int(s["bottles_per_case"]) for s in self._all_skus)
        total_loose = sum(int(s["sealed_bottles"]) % int(s["bottles_per_case"]) for s in self._all_skus)
        self.kpi_sku_count.set_values(str(len(self._all_skus)), "Active liquor SKUs")
        self.kpi_sealed_stock.set_values(
            f"{total_cases} Cases, {total_loose} Btls",
            f"{sum(int(s['sealed_bottles']) for s in self._all_skus)} sealed bottles",
        )
        pending = get_pending_shortages(self.conn)
        pending_btls = sum(int(p["shortage_bottles"]) for p in pending)
        self.kpi_shortages.set_values(
            f"{len(pending)} Item" + ("" if len(pending) == 1 else "s"),
            f"{pending_btls} bottles awaiting delivery" if pending else "All deliveries reconciled",
            alert=len(pending) > 0,
        )
        if self.session.is_admin:
            self._refresh_pending_shortages()
            if self._staged_invoice_id is not None:
                try:
                    self._staged_invoice = get_staged_invoice_details(self.conn, self._staged_invoice_id)
                    self._render_staging_table()
                except ValueError:
                    self._staged_invoice_id = None
                    self._staged_invoice = None

    def _render_stock_table(self) -> None:
        query = self.stock_search_input.text().strip().lower()
        cat = self.stock_cat_combo.currentData()

        filtered: list[dict[str, Any]] = []
        for sku in self._all_skus:
            if cat is not None and sku["category"] != cat:
                continue
            if query:
                hay = " ".join(
                    str(sku.get(k) or "") for k in ("brand_name", "ksbcl_code", "barcode", "size_ml")
                ).lower()
                if query not in hay:
                    continue
            filtered.append(sku)

        self._filtered_skus = filtered
        self.stock_table.setRowCount(len(filtered))
        for r_idx, sku in enumerate(filtered):
            stock = format_stock_display(int(sku["sealed_bottles"]), int(sku["bottles_per_case"]), 0)
            peg_row = get_active_price(self.conn, int(sku["id"]), 180)
            full_row = get_active_price(self.conn, int(sku["id"]), int(sku["size_ml"]))
            peg_txt = f"₹{float(peg_row['selling_price']):,.2f}" if peg_row else "—"
            full_txt = f"₹{float(full_row['selling_price']):,.2f}" if full_row else "—"

            vals = [
                sku["brand_name"],
                sku["category"],
                str(sku["size_ml"]),
                sku.get("barcode") or "—",
                stock["display"],
                f"{sku['open_ml']} ml",
                peg_txt,
                full_txt,
            ]
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, sku["id"])
                self.stock_table.setItem(r_idx, c_idx, item)

    def _get_selected_stock_sku(self) -> dict[str, Any] | None:
        rows = self.stock_table.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        return self._filtered_skus[idx] if 0 <= idx < len(self._filtered_skus) else None

    def _open_add_sku_dialog(self) -> None:
        dlg = _AddSkuDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return
        try:
            sku_id = add_sku(
                self.conn,
                self.session,
                brand_name=dlg.brand_input.text().strip(),
                size_ml=dlg.size_spin.value(),
                category=dlg.category_combo.currentText(),
                bottles_per_case=dlg.bpc_spin.value(),
                ksbcl_code=dlg.ksbcl_code_input.text().strip() or None,
                barcode=dlg.barcode_input.text().strip() or None,
            )
            if dlg.peg_price_spin.value() > 0:
                set_price(self.conn, self.session, sku_id, 180, dlg.peg_price_spin.value())
            if dlg.full_price_spin.value() > 0:
                set_price(self.conn, self.session, sku_id, dlg.size_spin.value(), dlg.full_price_spin.value())
        except Exception as exc:
            self._set_banner(self.stock_status_label, str(exc), "error")
            return

        self.refresh_data()
        self._set_banner(self.stock_status_label, f"Added new SKU #{sku_id}.", "success")
        self.data_changed.emit()

    def _open_add_stock_dialog(self) -> None:
        sku = self._get_selected_stock_sku()
        if sku is None:
            self._set_banner(self.stock_status_label, "Select a SKU row first to add stock.", "error")
            return
        dlg = _AddStockDialog(f"{sku['brand_name']} ({sku['size_ml']}ml)", self)
        if dlg.exec_() != QDialog.Accepted:
            return
        try:
            updated = add_stock(
                self.conn,
                self.session,
                int(sku["id"]),
                cases=dlg.cases_spin.value(),
                loose_bottles=dlg.loose_spin.value(),
                note=dlg.note_input.text().strip(),
            )
        except Exception as exc:
            self._set_banner(self.stock_status_label, str(exc), "error")
            return

        self.refresh_data()
        self._set_banner(
            self.stock_status_label,
            f"Updated {sku['brand_name']}: {updated['cases']} Cases, {updated['loose_bottles']} Btls "
            f"(Total {updated['total_sealed_bottles']}, Open {updated['open_ml']} ml).",
            "success",
        )
        self.data_changed.emit()

    def _open_update_price_dialog(self) -> None:
        sku = self._get_selected_stock_sku()
        if sku is None:
            self._set_banner(self.stock_status_label, "Select a SKU row first to update pricing.", "error")
            return
        dlg = _UpdatePriceDialog(f"{sku['brand_name']} ({sku['size_ml']}ml)", int(sku["size_ml"]), self)
        if dlg.exec_() != QDialog.Accepted:
            return
        pour_ml = int(dlg.pour_combo.currentData())
        try:
            set_price(
                self.conn,
                self.session,
                int(sku["id"]),
                pour_ml=pour_ml,
                selling_price=dlg.selling_spin.value(),
                cost_price=dlg.cost_spin.value(),
            )
        except Exception as exc:
            self._set_banner(self.stock_status_label, str(exc), "error")
            return

        self.refresh_data()
        self._set_banner(
            self.stock_status_label,
            f"Recorded new versioned price for {sku['brand_name']} ({pour_ml}ml): ₹{dlg.selling_spin.value():,.2f}.",
            "success",
        )
        self.data_changed.emit()

    def _browse_ksbcl_pdf(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Select KSBCL Bill of Invoice PDF", "", "PDF Files (*.pdf)"
        )
        if file_path:
            self.load_ksbcl_pdf(Path(file_path))

    def load_ksbcl_pdf(self, pdf_path: Path | str) -> dict[str, Any] | None:
        """Stage a KSBCL Bill of Invoice PDF and populate the pending verification table."""
        try:
            staged = stage_ksbcl_invoice(self.conn, self.session, Path(pdf_path))
        except (DuplicateInvoiceError, KsbclParserError, FileNotFoundError, ValueError) as exc:
            self._set_banner(self.ksbcl_status_label, str(exc), "error")
            return None

        self._staged_invoice_id = int(staged["id"])
        self._staged_invoice = staged
        self.staged_header_label.setText(
            f"Staged Invoice: {staged['invoice_no']} | Date: {staged['invoice_date']} | "
            f"Permit: {staged.get('permit_no') or 'N/A'} | Total: ₹{float(staged['total_amount']):,.2f}"
        )
        self.commit_invoice_btn.setEnabled(True)
        self._render_staging_table()
        self._set_banner(
            self.ksbcl_status_label,
            f"Staged {len(staged['items'])} line items (stock not modified yet). Verify or apply shortage notes.",
            "success",
        )
        return staged

    def _render_staging_table(self) -> None:
        if not self._staged_invoice:
            self.staging_table.setRowCount(0)
            return
        items = self._staged_invoice.get("items", [])
        self.staging_table.setRowCount(len(items))
        highlight_bg = QColor("#EED6D1")
        highlight_fg = QColor("#7A2016")
        for r_idx, it in enumerate(items):
            vals = [
                str(it["raw_item_name"]),
                str(it["size_ml"]),
                str(it["billed_cases"]),
                str(it["billed_loose_bottles"]),
                str(it["received_cases"]),
                str(it["received_loose_bottles"]),
                str(it["shortage_bottles"]),
                str(it["shortage_status"]),
            ]
            has_shortage = int(it["shortage_bottles"]) > 0
            for c_idx, val in enumerate(vals):
                cell = QTableWidgetItem(val)
                cell.setData(Qt.UserRole, int(it["id"]))
                if has_shortage:
                    cell.setBackground(highlight_bg)
                    cell.setForeground(highlight_fg)
                self.staging_table.setItem(r_idx, c_idx, cell)

    def apply_shortage_note_async(self) -> None:
        """Run natural-language shortage parsing inside a background QThread."""
        if not self._staged_invoice or self._staged_invoice_id is None:
            self._set_banner(self.ksbcl_status_label, "Stage a KSBCL PDF invoice first.", "error")
            return
        note = self.shortage_note_input.text().strip()
        if not note:
            self._set_banner(self.ksbcl_status_label, "Enter a shortage note first.", "error")
            return
        if self._parse_worker is not None and self._parse_worker.isRunning():
            return

        self.apply_note_btn.setEnabled(False)
        self._set_banner(self.ksbcl_status_label, "Parsing shortage note...", "info")

        self._parse_worker = ShortageParseWorker(
            instruction=note,
            staged_items=list(self._staged_invoice["items"]),
            llm_manager=self.llm_manager,
            parent=self,
        )
        self._parse_worker.finished_result.connect(self._on_shortage_parsed)
        self._parse_worker.failed_error.connect(self._on_shortage_parse_failed)
        self._parse_worker.start()

    def _on_shortage_parsed(self, result: dict[str, Any]) -> None:
        self.apply_note_btn.setEnabled(True)
        patches = result.get("patches", [])
        warnings = result.get("warnings", [])
        mode = result.get("mode", "fallback")

        if not patches:
            msg = "No shortage patches matched." + (f" Warnings: {'; '.join(warnings)}" if warnings else "")
            self._set_banner(self.ksbcl_status_label, msg, "error")
            self.shortage_parse_completed.emit(result)
            return

        try:
            assert self._staged_invoice_id is not None
            updated = apply_shortage_patches(self.conn, self.session, self._staged_invoice_id, patches)
        except Exception as exc:
            self._set_banner(self.ksbcl_status_label, str(exc), "error")
            self.shortage_parse_completed.emit(result)
            return

        self._staged_invoice = updated
        self._render_staging_table()
        msg = f"Applied {len(patches)} shortage patch(es) via {mode} mode."
        if warnings:
            msg += f" Notes: {'; '.join(warnings)}"
        self._set_banner(self.ksbcl_status_label, msg, "success")
        self.shortage_parse_completed.emit(result)

    def _on_shortage_parse_failed(self, err: str) -> None:
        self.apply_note_btn.setEnabled(True)
        self._set_banner(self.ksbcl_status_label, f"Shortage parse failed: {err}", "error")

    def apply_manual_shortage(self) -> None:
        if not self._staged_invoice or self._staged_invoice_id is None:
            self._set_banner(self.ksbcl_status_label, "Stage a KSBCL PDF invoice first.", "error")
            return
        rows = self.staging_table.selectionModel().selectedRows()
        if not rows:
            self._set_banner(self.ksbcl_status_label, "Select a staged line item first.", "error")
            return
        row_idx = rows[0].row()
        item_id = int(self.staging_table.item(row_idx, 0).data(Qt.UserRole))
        patch = {
            "invoice_item_id": item_id,
            "missing_cases": self.manual_missing_cases_spin.value(),
            "missing_loose_bottles": self.manual_missing_loose_spin.value(),
            "shortage_status": self.manual_status_combo.currentText(),
        }
        try:
            self._staged_invoice = apply_shortage_patches(
                self.conn, self.session, self._staged_invoice_id, [patch]
            )
        except Exception as exc:
            self._set_banner(self.ksbcl_status_label, str(exc), "error")
            return
        self._render_staging_table()
        self._set_banner(self.ksbcl_status_label, "Applied manual shortage update.", "success")

    def commit_current_staged_invoice(self) -> dict[str, Any] | None:
        if self._staged_invoice_id is None:
            self._set_banner(self.ksbcl_status_label, "No staged invoice to commit.", "error")
            return None
        try:
            committed = commit_staged_invoice(
                self.conn, self.session, self._staged_invoice_id, auto_create_missing_skus=True
            )
        except (InvoiceStateError, ValueError) as exc:
            self._set_banner(self.ksbcl_status_label, str(exc), "error")
            return None

        self.commit_invoice_btn.setEnabled(False)
        self._staged_invoice_id = None
        self._staged_invoice = None
        self.staging_table.setRowCount(0)
        self.shortage_note_input.clear()
        self.staged_header_label.setText(f"Committed Invoice: {committed['invoice_no']}")

        total_added = sum(int(i["received_bottles"]) for i in committed["items"])
        self._set_banner(
            self.ksbcl_status_label,
            f"Committed {committed['invoice_no']}: added {total_added} sealed bottles across "
            f"{len(committed['items'])} item(s) and logged ₹{committed['total_amount']:,.2f} KSBCL debit.",
            "success",
        )
        self.refresh_data()
        self.data_changed.emit()
        return committed

    def _refresh_pending_shortages(self) -> None:
        self._pending_shortages = get_pending_shortages(self.conn)
        self.shortages_table.setRowCount(len(self._pending_shortages))
        for r_idx, sh in enumerate(self._pending_shortages):
            vals = [
                str(sh["invoice_no"]),
                str(sh["invoice_date"]),
                str(sh["brand_name"]),
                str(sh["size_ml"]),
                f"{sh['billed_cases']}c + {sh['billed_loose_bottles']}b",
                str(sh["shortage_bottles"]),
                str(sh["shortage_status"]),
            ]
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, int(sh["invoice_item_id"]))
                self.shortages_table.setItem(r_idx, c_idx, item)

    def _sync_resolve_spins(self) -> None:
        rows = self.shortages_table.selectionModel().selectedRows()
        if not rows:
            return
        idx = rows[0].row()
        if 0 <= idx < len(self._pending_shortages):
            sh = self._pending_shortages[idx]
            bpc = int(sh["bottles_per_case"])
            short = int(sh["shortage_bottles"])
            self.arrived_cases_spin.setValue(short // bpc)
            self.arrived_loose_spin.setValue(short % bpc)

    def mark_selected_shortage_arrived(self) -> dict[str, Any] | None:
        rows = self.shortages_table.selectionModel().selectedRows()
        if not rows:
            self._set_banner(self.shortages_status_label, "Select a pending shortage row first.", "error")
            return None
        idx = rows[0].row()
        sh = self._pending_shortages[idx]
        try:
            res = resolve_shortage(
                self.conn,
                self.session,
                int(sh["invoice_item_id"]),
                arrived_cases=self.arrived_cases_spin.value(),
                arrived_loose=self.arrived_loose_spin.value(),
            )
        except Exception as exc:
            self._set_banner(self.shortages_status_label, str(exc), "error")
            return None

        self.refresh_data()
        self._set_banner(
            self.shortages_status_label,
            f"Resolved +{res['arrived_bottles']} btls for {sh['brand_name']}: "
            f"{res['cases']} Cases, {res['loose_bottles']} Btls (status: {res['shortage_status']}).",
            "success",
        )
        self.data_changed.emit()
        return res

    def wait_for_workers(self, timeout_ms: int = 3000) -> None:
        if self._parse_worker is not None and self._parse_worker.isRunning():
            self._parse_worker.wait(timeout_ms)
