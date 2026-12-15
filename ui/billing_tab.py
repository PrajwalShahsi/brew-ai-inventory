"""Portwell Editorial Counter Billing POS — Shift Lock, Dual Lanes, Category Tabs, Quick Pours & Returns."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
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
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.auth import AuthSession
from core.inventory_engine import (
    InventoryError,
    VALID_CATEGORIES,
    find_sku_by_barcode,
    format_stock_display,
    get_active_price,
    open_tagged_bottle,
    record_sale,
    search_skus,
)
from core.returns_engine import (
    AdminOverrideRequiredError,
    REVERSAL_REASONS,
    SaleAlreadyReversedError,
    replace_sale,
    void_sale,
)
from core.scanner_manager import DualScannerManager
from core.shift_engine import ShiftError, close_shift, get_active_shift, open_shift
from ui.components import StatusPillLabel

_TAG_CODE_RE = re.compile(r"^BTL-\d+$", re.IGNORECASE)
_CATEGORY_TABS: tuple[tuple[str, str | None], ...] = (
    ("ALL", None),
    ("WHISKY", "Whisky"),
    ("BRANDY", "Brandy"),
    ("RUM", "Rum"),
    ("VODKA", "Vodka"),
    ("GIN", "Gin"),
    ("WINE", "Wine"),
    ("BEER", "Beer"),
)


class _OpenShiftDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open Cashier Shift")
        self.setMinimumWidth(340)

        layout = QFormLayout(self)
        self.opening_cash_spin = QDoubleSpinBox()
        self.opening_cash_spin.setRange(0.0, 1000000.0)
        self.opening_cash_spin.setDecimals(2)
        self.opening_cash_spin.setPrefix("₹")
        self.opening_cash_spin.setValue(2000.0)

        layout.addRow("Opening Cash Drawer Float:", self.opening_cash_spin)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class _CloseShiftDialog(QDialog):
    def __init__(self, shift_info: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Close Shift & Cash Handover")
        self.setMinimumWidth(380)

        layout = QFormLayout(self)
        layout.addRow(
            QLabel(
                f"Shift #{shift_info['id']} opened at {str(shift_info['opened_at'])[11:19]} "
                f"(Opening Float: ₹{float(shift_info['opening_cash']):,.2f})"
            )
        )
        self.actual_cash_spin = QDoubleSpinBox()
        self.actual_cash_spin.setRange(0.0, 10000000.0)
        self.actual_cash_spin.setDecimals(2)
        self.actual_cash_spin.setPrefix("₹")

        self.notes_input = QLineEdit()
        self.notes_input.setPlaceholderText("Optional handover note")

        layout.addRow("Counted Cash in Drawer:", self.actual_cash_spin)
        layout.addRow("Handover Notes:", self.notes_input)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class _ScannerPortsDialog(QDialog):
    def __init__(self, manager: DualScannerManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configure Dual USB-COM Scanner Ports")
        self.setMinimumWidth(420)

        ports = manager.list_available_ports()
        active = manager.get_active_ports()

        layout = QFormLayout(self)
        self.lane1_combo = QComboBox()
        self.lane2_combo = QComboBox()
        for combo in (self.lane1_combo, self.lane2_combo):
            combo.addItem("Disabled / Not Connected", None)
            for p in ports:
                combo.addItem(f"{p['device']} — {p['description']}", p["device"])

        if active.get(1):
            idx = self.lane1_combo.findData(active[1])
            if idx >= 0:
                self.lane1_combo.setCurrentIndex(idx)
        if active.get(2):
            idx = self.lane2_combo.findData(active[2])
            if idx >= 0:
                self.lane2_combo.setCurrentIndex(idx)

        layout.addRow("Lane 1 (Worker A) Port:", self.lane1_combo)
        layout.addRow("Lane 2 (Worker B) Port:", self.lane2_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class _AdminOverrideDialog(QDialog):
    """Inline Admin credential prompt for reversing sales outside grace window or by another cashier."""

    def __init__(self, reason_msg: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Admin Override Required")
        self.setMinimumWidth(360)

        layout = QFormLayout(self)
        info = QLabel(reason_msg)
        info.setWordWrap(True)
        info.setObjectName("warningBanner")
        layout.addRow(info)

        self.username_input = QLineEdit()
        self.username_input.setPlaceholderText("Admin username")
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.Password)
        self.password_input.setPlaceholderText("Admin password")

        layout.addRow("Admin Username:", self.username_input)
        layout.addRow("Admin Password:", self.password_input)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class CancelSaleDialog(QDialog):
    """Dialog to cancel / return an active sale with reason and shelf-restock choice."""

    def __init__(self, sale_info: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Cancel / Return Sale #{sale_info['id']}")
        self.setMinimumWidth(400)

        layout = QFormLayout(self)
        summary = QLabel(
            f"Sale #{sale_info['id']}: {sale_info['brand_name']} — "
            f"{sale_info['pour_ml']} ml x {sale_info['quantity']} "
            f"(₹{float(sale_info['total_amount']):,.2f} via {str(sale_info['payment_mode']).upper()})"
        )
        summary.setWordWrap(True)
        summary.setStyleSheet("font-weight: 700; color: #162334; background: transparent;")
        layout.addRow(summary)

        self.reason_combo = QComboBox()
        self.reason_combo.addItems(list(REVERSAL_REASONS))
        self.reason_combo.currentTextChanged.connect(self._on_reason_changed)

        self.restock_checkbox = QCheckBox("Restock Liquor to Shelf")
        self.restock_checkbox.setChecked(True)

        layout.addRow("Reason:", self.reason_combo)
        layout.addRow("", self.restock_checkbox)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _on_reason_changed(self, text: str) -> None:
        self.restock_checkbox.setChecked(text != "Damaged / Spoiled")


class ReplaceSaleDialog(QDialog):
    """Dialog to atomically replace an active sale with a different SKU/pour/qty."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        sale_info: dict[str, Any],
        skus: list[dict[str, Any]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conn = conn
        self.sale_info = sale_info
        self._skus = skus
        self.setWindowTitle(f"Replace Sale #{sale_info['id']}")
        self.setMinimumWidth(460)

        layout = QFormLayout(self)
        orig_lbl = QLabel(
            f"Original Sale #{sale_info['id']}: {sale_info['brand_name']} — "
            f"{sale_info['pour_ml']} ml x {sale_info['quantity']} "
            f"(₹{float(sale_info['total_amount']):,.2f})"
        )
        orig_lbl.setWordWrap(True)
        orig_lbl.setStyleSheet("font-weight: 700; color: #162334; background: transparent;")
        layout.addRow(orig_lbl)

        self.sku_combo = QComboBox()
        for s in skus:
            self.sku_combo.addItem(f"{s['brand_name']} ({s['size_ml']} ml)", int(s["id"]))
        self.sku_combo.currentIndexChanged.connect(self._populate_pours)

        self.pour_combo = QComboBox()
        self.pour_combo.currentIndexChanged.connect(self._update_delta_preview)

        self.qty_spin = QSpinBox()
        self.qty_spin.setRange(1, 99)
        self.qty_spin.setValue(1)
        self.qty_spin.valueChanged.connect(self._update_delta_preview)

        self.payment_combo = QComboBox()
        self.payment_combo.addItems(["cash", "upi", "card", "credit"])
        idx = self.payment_combo.findText(str(sale_info["payment_mode"]))
        if idx >= 0:
            self.payment_combo.setCurrentIndex(idx)

        self.reason_combo = QComboBox()
        self.reason_combo.addItems(list(REVERSAL_REASONS))
        self.reason_combo.setCurrentText("Customer Changed Mind")
        self.reason_combo.currentTextChanged.connect(self._on_reason_changed)

        self.restock_checkbox = QCheckBox("Restock Original Liquor to Shelf")
        self.restock_checkbox.setChecked(True)

        self.settlement_preview = QLabel("Select replacement pour to preview settlement...")
        self.settlement_preview.setObjectName("infoBanner")
        self.settlement_preview.setWordWrap(True)

        layout.addRow("Replacement Brand:", self.sku_combo)
        layout.addRow("Replacement Pour:", self.pour_combo)
        layout.addRow("Quantity:", self.qty_spin)
        layout.addRow("Payment Mode:", self.payment_combo)
        layout.addRow("Reason:", self.reason_combo)
        layout.addRow("", self.restock_checkbox)
        layout.addRow(self.settlement_preview)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

        self._populate_pours()

    def _on_reason_changed(self, text: str) -> None:
        self.restock_checkbox.setChecked(text != "Damaged / Spoiled")

    def _populate_pours(self) -> None:
        self.pour_combo.blockSignals(True)
        self.pour_combo.clear()
        sku_id = self.sku_combo.currentData()
        if sku_id is not None:
            sku = next((s for s in self._skus if int(s["id"]) == int(sku_id)), None)
            if sku is not None:
                size_ml = int(sku["size_ml"])
                candidates = [p for p in (30, 60, 90, 180, 375) if p < size_ml] + [size_ml]
                for p in candidates:
                    pr = get_active_price(self.conn, int(sku_id), p)
                    if pr is not None:
                        price = float(pr["selling_price"])
                        self.pour_combo.addItem(f"{p} ml — ₹{price:,.2f}", (p, price))
        self.pour_combo.blockSignals(False)
        self._update_delta_preview()

    def _update_delta_preview(self) -> None:
        data = self.pour_combo.currentData()
        if not data:
            self.settlement_preview.setText("No priced pour available for selected replacement brand.")
            return
        _pour_ml, unit_price = data
        new_total = round(float(unit_price) * self.qty_spin.value(), 2)
        old_total = round(float(self.sale_info["total_amount"]), 2)
        delta = round(new_total - old_total, 2)
        if delta > 0:
            self.settlement_preview.setText(f"Collect ₹{delta:,.2f} extra from customer")
        elif delta < 0:
            self.settlement_preview.setText(f"Refund ₹{abs(delta):,.2f} to customer")
        else:
            self.settlement_preview.setText("Even swap — ₹0.00 difference")


class BillingTab(QWidget):
    """Portwell Editorial Counter POS with Shift Lock, Dual Lanes, Category Bar & Returns."""

    data_changed = pyqtSignal()
    shift_closed_logout = pyqtSignal()

    def __init__(
        self,
        conn: sqlite3.Connection,
        session: AuthSession,
        scanner_manager: DualScannerManager | None = None,
        enforce_shift_lock: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conn = conn
        self.session = session
        self.scanner_manager = scanner_manager
        self._enforce_shift_lock = bool(enforce_shift_lock)

        self._active_shift: dict[str, Any] | None = None
        self._all_skus: list[dict[str, Any]] = []
        self._filtered_skus: list[dict[str, Any]] = []
        self._selected_sku: dict[str, Any] | None = None
        self._selected_pour_ml: int | None = None
        self._active_prices: dict[int, float] = {}
        self._active_category: str | None = None

        self.lane_scans: dict[int, dict[str, Any] | None] = {1: None, 2: None}
        self.lane_history: dict[int, list[str]] = {1: [], 2: []}
        self._recent_sales: list[dict[str, Any]] = []

        self._build_ui()
        if self.scanner_manager is not None and self.scanner_manager.scan_received is not None:
            self.scanner_manager.scan_received.connect(self.handle_lane_scan)

        self.refresh_data()
        self.refresh_shift_state()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 8)
        root.setSpacing(6)

        # 0. Shift Status Bar (#ECE7DC, 1px solid #2B3B4E)
        shift_bar = QFrame()
        shift_bar.setObjectName("card")
        sb_layout = QHBoxLayout(shift_bar)
        sb_layout.setContentsMargins(10, 6, 10, 6)
        sb_layout.setSpacing(8)

        self.shift_pill = StatusPillLabel("SHIFT", variant="neutral", parent=shift_bar)
        self.shift_status_label = QLabel("Shift: Checking...")
        self.shift_status_label.setStyleSheet("font-weight: 700; color: #162334; background: transparent;")

        self.open_shift_btn = QPushButton("Open Shift (Enter Opening Cash)")
        self.open_shift_btn.setObjectName("primaryBtn")
        self.open_shift_btn.clicked.connect(self._on_open_shift_clicked)

        self.close_shift_btn = QPushButton("Close Shift & Lock")
        self.close_shift_btn.setObjectName("dangerBtn")
        self.close_shift_btn.clicked.connect(self._on_close_shift_clicked)

        self.scanner_ports_btn = QPushButton("Scanner Ports")
        self.scanner_ports_btn.clicked.connect(self._open_scanner_ports_dialog)

        sb_layout.addWidget(self.shift_pill)
        sb_layout.addWidget(self.shift_status_label, 1)
        sb_layout.addWidget(self.open_shift_btn)
        sb_layout.addWidget(self.close_shift_btn)
        sb_layout.addWidget(self.scanner_ports_btn)
        root.addWidget(shift_bar)

        # 1. Dual Async Counter Lanes — Lane 1 (Deep Navy) & Lane 2 (Olive Moss)
        lanes_row = QHBoxLayout()
        lanes_row.setSpacing(8)

        lane1_frame = QFrame()
        lane1_frame.setObjectName("laneCardNavy")
        l1_layout = QHBoxLayout(lane1_frame)
        l1_layout.setContentsMargins(8, 4, 8, 4)
        l1_layout.setSpacing(6)
        self.lane1_label = QLabel("Lane 1 (Worker A): Ready for USB-COM scan")
        self.lane1_label.setStyleSheet("font-weight: 700; font-size: 12px; color: #162334; background: transparent;")
        self.lane1_use_btn = QPushButton("Bill Lane 1")
        self.lane1_use_btn.setObjectName("primaryBtn")
        self.lane1_use_btn.clicked.connect(lambda: self.activate_lane_item(1))
        self.lane1_clear_btn = QPushButton("Clear Lane")
        self.lane1_clear_btn.clicked.connect(lambda: self.clear_lane(1))
        l1_layout.addWidget(self.lane1_label, 1)
        l1_layout.addWidget(self.lane1_use_btn)
        l1_layout.addWidget(self.lane1_clear_btn)

        lane2_frame = QFrame()
        lane2_frame.setObjectName("laneCardOlive")
        l2_layout = QHBoxLayout(lane2_frame)
        l2_layout.setContentsMargins(8, 4, 8, 4)
        l2_layout.setSpacing(6)
        self.lane2_label = QLabel("Lane 2 (Worker B): Ready for USB-COM scan")
        self.lane2_label.setStyleSheet("font-weight: 700; font-size: 12px; color: #162334; background: transparent;")
        self.lane2_use_btn = QPushButton("Bill Lane 2")
        self.lane2_use_btn.setObjectName("successBtn")
        self.lane2_use_btn.clicked.connect(lambda: self.activate_lane_item(2))
        self.lane2_clear_btn = QPushButton("Clear Lane")
        self.lane2_clear_btn.clicked.connect(lambda: self.clear_lane(2))
        l2_layout.addWidget(self.lane2_label, 1)
        l2_layout.addWidget(self.lane2_use_btn)
        l2_layout.addWidget(self.lane2_clear_btn)

        lanes_row.addWidget(lane1_frame, 1)
        lanes_row.addWidget(lane2_frame, 1)
        root.addLayout(lanes_row)

        # 2. USB HID Barcode / Tag Scanner + Portwell Category Filter Strip
        scanner_row = QHBoxLayout()
        scanner_row.setSpacing(6)
        scan_lbl = QLabel("SCANNER")
        scan_lbl.setObjectName("sectionLabel")
        self.scanner_input = QLineEdit()
        self.scanner_input.setObjectName("scannerInput")
        self.scanner_input.setPlaceholderText(
            "Scan USB Barcode or Bottle Tag (e.g. BTL-0001) and press Enter..."
        )
        self.scanner_input.returnPressed.connect(self.handle_scanner_input)

        self.scan_lookup_btn = QPushButton("LOOKUP")
        self.scan_lookup_btn.setObjectName("primaryBtn")
        self.scan_lookup_btn.clicked.connect(self.handle_scanner_input)

        scanner_row.addWidget(scan_lbl)
        scanner_row.addWidget(self.scanner_input, 1)
        scanner_row.addWidget(self.scan_lookup_btn)
        root.addLayout(scanner_row)

        self.status_banner = QLabel("")
        self.status_banner.setObjectName("infoBanner")
        self.status_banner.setVisible(False)
        root.addWidget(self.status_banner)

        # 3. Main Vertical Split: Top (Catalog | Quick Pour) / Bottom (Today's Recent Sales)
        self.main_vsplitter = QSplitter(Qt.Vertical)
        self.main_vsplitter.setChildrenCollapsible(False)

        mid_splitter = QSplitter(Qt.Horizontal)
        mid_splitter.setChildrenCollapsible(False)

        left_panel = QGroupBox("LIQUOR CATALOG")
        left_panel.setMinimumWidth(330)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(8, 8, 8, 8)
        left_layout.setSpacing(6)

        # Portwell bordered uppercase Category Filter Grid (4x2 fits cleanly at 960px and 1366px)
        cat_grid = QGridLayout()
        cat_grid.setSpacing(4)
        self.category_button_group = QButtonGroup(self)
        self.category_button_group.setExclusive(True)
        self.category_tab_buttons: dict[str | None, QPushButton] = {}
        for idx, (label, cat_val) in enumerate(_CATEGORY_TABS):
            cbtn = QPushButton(label)
            cbtn.setObjectName("categoryTabBtn")
            cbtn.setCheckable(True)
            cbtn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            if cat_val is None:
                cbtn.setChecked(True)
            cbtn.clicked.connect(lambda _checked, val=cat_val: self._on_category_tab_clicked(val))
            self.category_button_group.addButton(cbtn)
            self.category_tab_buttons[cat_val] = cbtn
            cat_grid.addWidget(cbtn, idx // 4, idx % 4)
        left_layout.addLayout(cat_grid)

        # Search input + synced hidden/compact category_combo (preserved for backward compatibility)
        filter_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter by brand name, KSBCL code, or barcode...")
        self.search_input.textChanged.connect(self._apply_local_filter)

        self.category_combo = QComboBox()
        self.category_combo.addItem("All Categories", None)
        for cat in sorted(VALID_CATEGORIES):
            self.category_combo.addItem(cat, cat)
        self.category_combo.currentIndexChanged.connect(self._on_category_combo_changed)
        self.category_combo.setVisible(False)

        filter_row.addWidget(self.search_input, 1)
        filter_row.addWidget(self.category_combo)
        left_layout.addLayout(filter_row)

        self.sku_table = QTableWidget(0, 6)
        self.sku_table.setHorizontalHeaderLabels(
            ["BRAND", "CATEGORY", "SIZE (ML)", "SEALED STOCK", "OPEN (ML)", "BARCODE"]
        )
        self.sku_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sku_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.sku_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.sku_table.setAlternatingRowColors(True)
        self.sku_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.sku_table.verticalHeader().setVisible(False)
        self.sku_table.verticalHeader().setDefaultSectionSize(30)
        self.sku_table.setMinimumHeight(120)
        self.sku_table.itemSelectionChanged.connect(self._on_sku_table_selection)
        left_layout.addWidget(self.sku_table, 1)

        right_panel = QGroupBox("QUICK POUR & BILLING")
        right_panel.setMinimumWidth(290)
        right_outer_layout = QVBoxLayout(right_panel)
        right_outer_layout.setContentsMargins(4, 6, 4, 4)
        right_outer_layout.setSpacing(0)

        self.quick_pour_scroll = QScrollArea()
        self.quick_pour_scroll.setWidgetResizable(True)
        self.quick_pour_scroll.setFrameShape(QFrame.NoFrame)
        self.quick_pour_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self.quick_pour_content = QWidget()
        self.quick_pour_content.setStyleSheet("QWidget { background: transparent; }")
        right_layout = QVBoxLayout(self.quick_pour_content)
        right_layout.setContentsMargins(6, 4, 6, 6)
        right_layout.setSpacing(8)

        self.selected_sku_label = QLabel("Select a brand or scan a barcode")
        self.selected_sku_label.setStyleSheet(
            "font-size: 14px; font-weight: 800; color: #162334; background: transparent;"
        )
        self.selected_sku_label.setWordWrap(True)
        self.selected_sku_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        right_layout.addWidget(self.selected_sku_label)

        self.stock_display_label = QLabel("Stock: —")
        self.stock_display_label.setStyleSheet(
            "font-size: 12px; font-weight: 700; color: #16355D; background: transparent;"
        )
        self.stock_display_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        right_layout.addWidget(self.stock_display_label)

        tag_row = QHBoxLayout()
        tag_row.setSpacing(6)
        tag_lbl = QLabel("TAG")
        tag_lbl.setObjectName("sectionLabel")
        self.tag_combo = QComboBox()
        self.tag_combo.setMinimumHeight(30)
        self.tag_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.tag_combo.currentIndexChanged.connect(self._on_tag_changed)
        self.open_tag_btn = QPushButton("OPEN & TAG BOTTLE")
        self.open_tag_btn.setMinimumHeight(30)
        self.open_tag_btn.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.open_tag_btn.clicked.connect(self.handle_open_tagged_bottle)
        tag_row.addWidget(tag_lbl)
        tag_row.addWidget(self.tag_combo, 1)
        tag_row.addWidget(self.open_tag_btn)
        right_layout.addLayout(tag_row)

        self.tag_status_label = QLabel("")
        self.tag_status_label.setObjectName("warningBanner")
        self.tag_status_label.setWordWrap(True)
        self.tag_status_label.setVisible(False)
        right_layout.addWidget(self.tag_status_label)

        # Structured Quick-Pour Grid (compact fixed vertical heights so buttons never collide)
        pour_grid = QGridLayout()
        pour_grid.setHorizontalSpacing(6)
        pour_grid.setVerticalSpacing(8)
        self.pour_button_group = QButtonGroup(self)
        self.pour_button_group.setExclusive(True)
        self.pour_buttons: dict[str, QPushButton] = {}

        button_specs = [
            ("30", "30 ml", 0, 0),
            ("60", "60 ml", 0, 1),
            ("90", "90 ml", 0, 2),
            ("180", "180 ml", 1, 0),
            ("375", "375 ml", 1, 1),
            ("full", "Full Bottle", 1, 2),
        ]
        for key, label, r, c in button_specs:
            btn = QPushButton(label)
            btn.setObjectName("pourBtn")
            btn.setCheckable(True)
            btn.setEnabled(False)
            btn.setMinimumHeight(34)
            btn.setMaximumHeight(44)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.clicked.connect(lambda _checked, k=key: self._on_pour_button_clicked(k))
            self.pour_button_group.addButton(btn)
            self.pour_buttons[key] = btn
            pour_grid.addWidget(btn, r, c)

        right_layout.addLayout(pour_grid)

        form_grid = QGridLayout()
        form_grid.setHorizontalSpacing(6)
        form_grid.setVerticalSpacing(8)

        qty_lbl = QLabel("QTY")
        qty_lbl.setObjectName("sectionLabel")
        form_grid.addWidget(qty_lbl, 0, 0)
        self.qty_spin = QSpinBox()
        self.qty_spin.setRange(1, 99)
        self.qty_spin.setValue(1)
        self.qty_spin.setMinimumHeight(30)
        self.qty_spin.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.qty_spin.valueChanged.connect(self._update_total_preview)
        form_grid.addWidget(self.qty_spin, 0, 1)

        pay_lbl = QLabel("PAYMENT")
        pay_lbl.setObjectName("sectionLabel")
        form_grid.addWidget(pay_lbl, 0, 2)
        self.payment_combo = QComboBox()
        self.payment_combo.addItems(["cash", "upi", "card", "credit"])
        self.payment_combo.setMinimumHeight(30)
        self.payment_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.payment_combo.currentTextChanged.connect(self._on_payment_mode_changed)
        form_grid.addWidget(self.payment_combo, 0, 3)

        cust_lbl = QLabel("CUSTOMER")
        cust_lbl.setObjectName("sectionLabel")
        form_grid.addWidget(cust_lbl, 1, 0)
        self.customer_input = QLineEdit()
        self.customer_input.setPlaceholderText("Optional (recommended for credit)")
        self.customer_input.setMinimumHeight(30)
        self.customer_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        form_grid.addWidget(self.customer_input, 1, 1, 1, 3)

        right_layout.addLayout(form_grid)

        self.total_preview_label = QLabel("Total: ₹0.00")
        self.total_preview_label.setStyleSheet(
            "font-size: 16px; font-weight: 800; color: #16355D; background: transparent;"
        )
        self.total_preview_label.setMinimumHeight(24)
        self.total_preview_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        right_layout.addWidget(self.total_preview_label)

        self.record_sale_btn = QPushButton("RECORD SALE")
        self.record_sale_btn.setObjectName("primaryBtn")
        self.record_sale_btn.setMinimumHeight(38)
        self.record_sale_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.record_sale_btn.clicked.connect(self.handle_record_sale)
        right_layout.addWidget(self.record_sale_btn)
        right_layout.addStretch(1)

        self.quick_pour_scroll.setWidget(self.quick_pour_content)
        right_outer_layout.addWidget(self.quick_pour_scroll)

        mid_splitter.addWidget(left_panel)
        mid_splitter.addWidget(right_panel)
        mid_splitter.setStretchFactor(0, 3)
        mid_splitter.setStretchFactor(1, 2)

        # 4. Bottom: Today's Recent Sales Table + Cancel/Replace Controls
        sales_box = QGroupBox("TODAY'S RECENT SALES")
        sales_box.setMinimumHeight(120)
        sales_layout = QVBoxLayout(sales_box)
        sales_layout.setContentsMargins(8, 8, 8, 8)
        sales_layout.setSpacing(6)
        self.recent_sales_table = QTableWidget(0, 8)
        self.recent_sales_table.setHorizontalHeaderLabels(
            ["TIME", "BRAND", "POUR (ML)", "QTY", "TOTAL (₹)", "PAYMENT", "TAG", "STATUS"]
        )
        self.recent_sales_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.recent_sales_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.recent_sales_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.recent_sales_table.setAlternatingRowColors(True)
        self.recent_sales_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.recent_sales_table.verticalHeader().setVisible(False)
        self.recent_sales_table.verticalHeader().setDefaultSectionSize(28)
        self.recent_sales_table.setMinimumHeight(72)
        sales_layout.addWidget(self.recent_sales_table, 1)

        sales_actions = QHBoxLayout()
        self.cancel_sale_btn = QPushButton("Cancel / Return Sale")
        self.cancel_sale_btn.setObjectName("dangerBtn")
        self.cancel_sale_btn.clicked.connect(self._on_cancel_sale_clicked)

        self.replace_sale_btn = QPushButton("Replace Sale")
        self.replace_sale_btn.setObjectName("primaryBtn")
        self.replace_sale_btn.clicked.connect(self._on_replace_sale_clicked)

        self.settlement_banner = QLabel("")
        self.settlement_banner.setObjectName("infoBanner")
        self.settlement_banner.setVisible(False)

        sales_actions.addWidget(self.cancel_sale_btn)
        sales_actions.addWidget(self.replace_sale_btn)
        sales_actions.addWidget(self.settlement_banner, 1)
        sales_layout.addLayout(sales_actions)

        self.main_vsplitter.addWidget(mid_splitter)
        self.main_vsplitter.addWidget(sales_box)
        self.main_vsplitter.setStretchFactor(0, 3)
        self.main_vsplitter.setStretchFactor(1, 1)
        self.main_vsplitter.setSizes([360, 145])
        root.addWidget(self.main_vsplitter, 1)

        self.scanner_input.setFocus()

    def _on_category_tab_clicked(self, cat_val: str | None) -> None:
        self._active_category = cat_val
        self.category_combo.blockSignals(True)
        idx = self.category_combo.findData(cat_val)
        if idx >= 0:
            self.category_combo.setCurrentIndex(idx)
        self.category_combo.blockSignals(False)
        self._apply_local_filter()

    def _on_category_combo_changed(self) -> None:
        cat_val = self.category_combo.currentData()
        self._active_category = cat_val
        btn = self.category_tab_buttons.get(cat_val)
        if btn is not None:
            btn.setChecked(True)
        self._apply_local_filter()

    # ------------------------------------------------------------------
    # Shift Lock Lifecycle
    # ------------------------------------------------------------------
    def is_billing_locked(self) -> bool:
        if self.session.is_admin or not self._enforce_shift_lock:
            return False
        return self._active_shift is None

    def refresh_shift_state(self) -> dict[str, Any] | None:
        self._active_shift = get_active_shift(self.conn, self.session.user_id)
        locked = self.is_billing_locked()

        if self._active_shift is not None:
            self.shift_pill.set_variant("success", "SHIFT OPEN")
            self.shift_status_label.setText(
                f"Shift #{self._active_shift['id']} ({self.session.username}) • "
                f"Float: ₹{float(self._active_shift['opening_cash']):,.2f} • "
                f"Opened {str(self._active_shift['opened_at'])[11:19]}"
            )
            self.open_shift_btn.setVisible(False)
            self.close_shift_btn.setVisible(True)
        elif self.session.is_admin:
            self.shift_pill.set_variant("info", "ADMIN")
            self.shift_status_label.setText(
                f"Admin Counter Access ({self.session.username}) — Optional shift tracking"
            )
            self.open_shift_btn.setVisible(True)
            self.close_shift_btn.setVisible(False)
        else:
            self.shift_pill.set_variant("danger", "SHIFT LOCKED")
            self.shift_status_label.setText(
                f"Open Shift with Opening Cash ({self.session.username}) to enable billing"
            )
            self.open_shift_btn.setVisible(True)
            self.close_shift_btn.setVisible(False)

        self.record_sale_btn.setEnabled(not locked)
        self.open_tag_btn.setEnabled(not locked)
        self.scanner_input.setEnabled(not locked)
        self.scan_lookup_btn.setEnabled(not locked)
        self.lane1_use_btn.setEnabled(not locked)
        self.lane2_use_btn.setEnabled(not locked)
        self.cancel_sale_btn.setEnabled(not locked)
        self.replace_sale_btn.setEnabled(not locked)

        if locked:
            for btn in self.pour_buttons.values():
                btn.setEnabled(False)
        elif self._selected_sku is not None:
            self._load_selected_sku(self._selected_sku)

        return self._active_shift

    def _on_open_shift_clicked(self) -> None:
        dlg = _OpenShiftDialog(self)
        if dlg.exec_() == QDialog.Accepted:
            self.open_cashier_shift(dlg.opening_cash_spin.value())

    def open_cashier_shift(self, opening_cash: float) -> dict[str, Any] | None:
        try:
            shift = open_shift(self.conn, self.session, opening_cash)
        except (ShiftError, ValueError, TypeError) as exc:
            self._set_status(str(exc), "error")
            return None

        self.refresh_shift_state()
        self._set_status(
            f"Shift #{shift['id']} opened with ₹{float(shift['opening_cash']):,.2f} opening float.",
            "success",
        )
        self.scanner_input.setFocus()
        return shift

    def _on_close_shift_clicked(self) -> None:
        if self._active_shift is None:
            return
        dlg = _CloseShiftDialog(self._active_shift, self)
        if dlg.exec_() == QDialog.Accepted:
            self.close_cashier_shift(dlg.actual_cash_spin.value(), dlg.notes_input.text().strip())

    def close_cashier_shift(self, actual_cash: float, notes: str = "") -> dict[str, Any] | None:
        try:
            summary = close_shift(self.conn, self.session, actual_cash, notes=notes)
        except (ShiftError, ValueError, TypeError) as exc:
            self._set_status(str(exc), "error")
            return None

        self.refresh_shift_state()
        self._set_status(
            f"Shift #{summary['id']} closed | Expected: ₹{summary['expected_cash']:,.2f} | "
            f"Actual: ₹{summary['actual_cash']:,.2f} | Variance: ₹{summary['cash_variance']:,.2f}.",
            "info",
        )
        self.data_changed.emit()
        self.shift_closed_logout.emit()
        return summary

    # ------------------------------------------------------------------
    # Dual Async USB-COM Scanner Lanes
    # ------------------------------------------------------------------
    def _open_scanner_ports_dialog(self) -> None:
        if self.scanner_manager is None:
            self._set_status("Scanner manager is not attached.", "error")
            return
        dlg = _ScannerPortsDialog(self.scanner_manager, self)
        if dlg.exec_() == QDialog.Accepted:
            p1 = dlg.lane1_combo.currentData()
            p2 = dlg.lane2_combo.currentData()
            started = self.scanner_manager.start(p1, p2)
            self._set_status(
                f"Scanner ports configured — Lane 1: {p1 or 'Off'} ({started[1]}), "
                f"Lane 2: {p2 or 'Off'} ({started[2]}).",
                "info",
            )

    def handle_lane_scan(self, lane_id: int, raw_code: str) -> None:
        code = (raw_code or "").strip()
        if lane_id not in (1, 2) or not code:
            return

        self.lane_history[lane_id].append(code)
        target_label = self.lane1_label if lane_id == 1 else self.lane2_label
        worker_name = "Worker A" if lane_id == 1 else "Worker B"

        if _TAG_CODE_RE.match(code):
            row = self.conn.execute(
                "SELECT tag_code, sku_id, remaining_ml, status FROM open_bottle_tags WHERE UPPER(tag_code) = ?;",
                (code.upper(),),
            ).fetchone()
            if row is not None and row["status"] == "open":
                self.lane_scans[lane_id] = {
                    "sku_id": int(row["sku_id"]),
                    "tag_code": str(row["tag_code"]),
                    "code": code,
                }
                target_label.setText(
                    f"Lane {lane_id} ({worker_name}): Tag {row['tag_code']} ({row['remaining_ml']} ml)"
                )
                return

        sku = find_sku_by_barcode(self.conn, code)
        if sku is not None:
            self.lane_scans[lane_id] = {
                "sku_id": int(sku["id"]),
                "tag_code": None,
                "code": code,
            }
            target_label.setText(
                f"Lane {lane_id} ({worker_name}): {sku['brand_name']} ({sku['size_ml']}ml)"
            )
        else:
            self.lane_scans[lane_id] = {"sku_id": None, "tag_code": None, "code": code}
            target_label.setText(f"Lane {lane_id} ({worker_name}): Unknown barcode {code}")

    def clear_lane(self, lane_id: int) -> None:
        """Clear a pre-bill mis-scanned lane slot immediately with zero DB writes."""
        if lane_id not in (1, 2):
            return
        self.lane_scans[lane_id] = None
        if lane_id == 1:
            self.lane1_label.setText("Lane 1 (Worker A): Ready for USB-COM scan")
        else:
            self.lane2_label.setText("Lane 2 (Worker B): Ready for USB-COM scan")

    def activate_lane_item(self, lane_id: int) -> bool:
        if self.is_billing_locked():
            self._set_status("Open a cashier shift before billing.", "error")
            return False
        entry = self.lane_scans.get(lane_id)
        if not entry or entry.get("sku_id") is None:
            self._set_status(f"No matched item scanned on Lane {lane_id} yet.", "error")
            return False

        self.refresh_data()
        sku = next((s for s in self._all_skus if int(s["id"]) == int(entry["sku_id"])), None)
        if sku is None:
            return False
        self._load_selected_sku(sku, select_tag_code=entry.get("tag_code"))
        self._set_status(
            f"Loaded Lane {lane_id} item: {sku['brand_name']} ({sku['size_ml']} ml).",
            "success",
        )
        return True

    # ------------------------------------------------------------------
    # Catalog, HID Scanner, Quick Pour & Sales
    # ------------------------------------------------------------------
    def _set_status(self, message: str, kind: str = "info") -> None:
        obj_map = {"info": "infoBanner", "success": "successBanner", "error": "errorBanner"}
        self.status_banner.setObjectName(obj_map.get(kind, "infoBanner"))
        self.status_banner.style().unpolish(self.status_banner)
        self.status_banner.style().polish(self.status_banner)
        self.status_banner.setText(message)
        self.status_banner.setVisible(bool(message))

    def refresh_data(self) -> None:
        prev_sku_id = self._selected_sku["id"] if self._selected_sku else None
        self._all_skus = search_skus(self.conn, "")
        self._apply_local_filter()
        if prev_sku_id is not None:
            self.select_sku_by_id(prev_sku_id)
        self._refresh_recent_sales()

    def _apply_local_filter(self) -> None:
        query = self.search_input.text().strip().lower()
        cat = self._active_category

        filtered: list[dict[str, Any]] = []
        for sku in self._all_skus:
            if cat is not None and sku["category"] != cat:
                continue
            if query:
                haystack = " ".join(
                    str(sku.get(k) or "") for k in ("brand_name", "ksbcl_code", "barcode", "size_ml")
                ).lower()
                if query not in haystack:
                    continue
            filtered.append(sku)

        self._filtered_skus = filtered
        self.sku_table.blockSignals(True)
        self.sku_table.setRowCount(len(filtered))
        for row_idx, sku in enumerate(filtered):
            stock = format_stock_display(sku["sealed_bottles"], sku["bottles_per_case"], 0)
            values = [
                sku["brand_name"],
                sku["category"],
                str(sku["size_ml"]),
                stock["display"],
                f"{sku['open_ml']} ml",
                sku.get("barcode") or "—",
            ]
            for col_idx, val in enumerate(values):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, sku["id"])
                self.sku_table.setItem(row_idx, col_idx, item)
        self.sku_table.blockSignals(False)

    def _on_sku_table_selection(self) -> None:
        selected_rows = self.sku_table.selectionModel().selectedRows()
        if not selected_rows:
            return
        row_idx = selected_rows[0].row()
        if 0 <= row_idx < len(self._filtered_skus):
            self._load_selected_sku(self._filtered_skus[row_idx])

    def select_sku_by_id(self, sku_id: int) -> bool:
        target = next((s for s in self._all_skus if int(s["id"]) == int(sku_id)), None)
        if target is None:
            return False
        self._load_selected_sku(target)
        for row_idx, sku in enumerate(self._filtered_skus):
            if int(sku["id"]) == int(sku_id):
                self.sku_table.blockSignals(True)
                self.sku_table.selectRow(row_idx)
                self.sku_table.blockSignals(False)
                break
        return True

    def _load_selected_sku(self, sku: dict[str, Any], select_tag_code: str | None = None) -> None:
        self._selected_sku = sku
        self._selected_pour_ml = None
        self._active_prices = {}

        size_ml = int(sku["size_ml"])
        stock_info = format_stock_display(
            int(sku["sealed_bottles"]),
            int(sku["bottles_per_case"]),
            int(sku["open_ml"]),
        )
        self.selected_sku_label.setText(f"{sku['brand_name']} ({size_ml} ml) — {sku['category']}")
        self.stock_display_label.setText(f"Stock: {stock_info['display']}")

        tag_rows = self.conn.execute(
            """
            SELECT tag_code, remaining_ml FROM open_bottle_tags
            WHERE sku_id = ? AND status = 'open'
            ORDER BY id ASC;
            """,
            (sku["id"],),
        ).fetchall()

        self.tag_combo.blockSignals(True)
        self.tag_combo.clear()
        self.tag_combo.addItem("Untagged / Bar Open Pool", None)
        selected_tag_idx = 0
        for idx, tr in enumerate(tag_rows, start=1):
            tcode = str(tr["tag_code"])
            rem = int(tr["remaining_ml"])
            self.tag_combo.addItem(f"{tcode} ({rem} ml remaining)", tcode)
            if select_tag_code and tcode.upper() == select_tag_code.upper():
                selected_tag_idx = idx
        self.tag_combo.setCurrentIndex(selected_tag_idx)
        self.tag_combo.blockSignals(False)
        self._on_tag_changed()

        self.pour_button_group.setExclusive(False)
        for btn in self.pour_buttons.values():
            btn.setChecked(False)
        self.pour_button_group.setExclusive(True)

        locked = self.is_billing_locked()
        first_enabled_key: str | None = None
        for key, btn in self.pour_buttons.items():
            pour_ml = size_ml if key == "full" else int(key)
            label_prefix = f"Full ({size_ml} ml)" if key == "full" else f"{pour_ml} ml"

            if pour_ml > size_ml:
                btn.setText(f"{label_prefix}\nN/A")
                btn.setEnabled(False)
                btn.setProperty("pour_ml", None)
                continue

            price_row = get_active_price(self.conn, int(sku["id"]), pour_ml)
            if price_row is None:
                btn.setText(f"{label_prefix}\nNo Price")
                btn.setEnabled(False)
                btn.setProperty("pour_ml", None)
            else:
                price = float(price_row["selling_price"])
                self._active_prices[pour_ml] = price
                btn.setText(f"{label_prefix}\n₹{price:,.2f}")
                btn.setEnabled(not locked)
                btn.setProperty("pour_ml", pour_ml)
                if first_enabled_key is None and not locked:
                    first_enabled_key = key

        if first_enabled_key is not None:
            self.pour_buttons[first_enabled_key].setChecked(True)
            self._on_pour_button_clicked(first_enabled_key)
        else:
            self._update_total_preview()

    def select_pour_ml(self, pour_ml: int) -> bool:
        if self._selected_sku is None or self.is_billing_locked():
            return False
        size_ml = int(self._selected_sku["size_ml"])
        key = "full" if pour_ml == size_ml else str(pour_ml)
        btn = self.pour_buttons.get(key)
        if btn is None or not btn.isEnabled():
            return False
        btn.setChecked(True)
        self._on_pour_button_clicked(key)
        return True

    def _on_pour_button_clicked(self, key: str) -> None:
        if self._selected_sku is None:
            return
        btn = self.pour_buttons[key]
        pour_val = btn.property("pour_ml")
        self._selected_pour_ml = int(pour_val) if pour_val is not None else None
        self._update_total_preview()

    def _on_tag_changed(self) -> None:
        tag_code = self.tag_combo.currentData()
        if not tag_code:
            self.tag_status_label.setVisible(False)
            return
        row = self.conn.execute(
            "SELECT remaining_ml, status FROM open_bottle_tags WHERE tag_code = ?;",
            (tag_code,),
        ).fetchone()
        if row is not None:
            self.tag_status_label.setText(
                f"Active Tag {tag_code}: {row['remaining_ml']} ml remaining ({row['status'].upper()})"
            )
            self.tag_status_label.setVisible(True)

    def _on_payment_mode_changed(self, mode: str) -> None:
        if mode == "credit":
            self.customer_input.setStyleSheet("border: 2px solid #A83224; background-color: #E8DFC8;")
            self.customer_input.setPlaceholderText("Customer name required for credit ledger")
        else:
            self.customer_input.setStyleSheet("")
            self.customer_input.setPlaceholderText("Optional (recommended for credit)")

    def _update_total_preview(self) -> None:
        if self._selected_pour_ml is None or self._selected_pour_ml not in self._active_prices:
            self.total_preview_label.setText("Total: ₹0.00")
            return
        total = self._active_prices[self._selected_pour_ml] * self.qty_spin.value()
        self.total_preview_label.setText(f"Total: ₹{total:,.2f}")

    def handle_scanner_input(self) -> None:
        if self.is_billing_locked():
            self._set_status("Open a cashier shift before scanning or billing.", "error")
            return
        scanned = self.scanner_input.text().strip()
        if not scanned:
            return

        if _TAG_CODE_RE.match(scanned):
            normalized_tag = scanned.upper()
            row = self.conn.execute(
                "SELECT tag_code, sku_id, remaining_ml, status FROM open_bottle_tags WHERE UPPER(tag_code) = ?;",
                (normalized_tag,),
            ).fetchone()
            if row is None or row["status"] != "open":
                self._set_status(f"Bottle tag {normalized_tag} not found or already empty.", "error")
            else:
                self.refresh_data()
                sku = next((s for s in self._all_skus if int(s["id"]) == int(row["sku_id"])), None)
                if sku is not None:
                    self._load_selected_sku(sku, select_tag_code=str(row["tag_code"]))
                    self._set_status(
                        f"Selected tagged bottle {row['tag_code']} ({sku['brand_name']}, {row['remaining_ml']} ml left).",
                        "success",
                    )
        else:
            sku = find_sku_by_barcode(self.conn, scanned)
            if sku is None:
                self._set_status(f"No active SKU found for barcode {scanned!r}.", "error")
            else:
                self.refresh_data()
                self.select_sku_by_id(int(sku["id"]))
                self._set_status(
                    f"Scanned barcode {scanned}: selected {sku['brand_name']} ({sku['size_ml']} ml).",
                    "success",
                )

        self.scanner_input.clear()
        self.scanner_input.setFocus()

    def handle_open_tagged_bottle(self) -> dict[str, Any] | None:
        if self.is_billing_locked():
            self._set_status("Open a cashier shift before opening bottles.", "error")
            return None
        if self._selected_sku is None:
            self._set_status("Select a SKU first before opening a tagged bottle.", "error")
            return None
        try:
            tag = open_tagged_bottle(self.conn, self.session, int(self._selected_sku["id"]))
        except (InventoryError, ValueError) as exc:
            self._set_status(str(exc), "error")
            return None

        self.refresh_data()
        sku = next((s for s in self._all_skus if int(s["id"]) == int(tag["sku_id"])), None)
        if sku is not None:
            self._load_selected_sku(sku, select_tag_code=tag["tag_code"])
        self._set_status(
            f"Opened tagged bottle {tag['tag_code']} ({tag['remaining_ml']} ml). "
            f"Write {tag['tag_code']} on the bottle neck sticker.",
            "success",
        )
        self.data_changed.emit()
        return tag

    def handle_record_sale(self) -> dict[str, Any] | None:
        if self.is_billing_locked():
            self._set_status("Open a cashier shift before recording sales.", "error")
            return None
        if self._selected_sku is None:
            self._set_status("Select a SKU or scan a barcode before recording a sale.", "error")
            return None
        if self._selected_pour_ml is None:
            self._set_status("Select an available pour size before recording a sale.", "error")
            return None

        tag_code = self.tag_combo.currentData()
        payment_mode = self.payment_combo.currentText()
        customer_name = self.customer_input.text().strip() or None
        qty = self.qty_spin.value()

        try:
            result = record_sale(
                self.conn,
                self.session,
                sku_id=int(self._selected_sku["id"]),
                pour_ml=self._selected_pour_ml,
                quantity=qty,
                payment_mode=payment_mode,
                customer_name=customer_name,
                tag_code=tag_code,
            )
        except (InventoryError, ValueError) as exc:
            self._set_status(str(exc), "error")
            return None

        sku_id = int(self._selected_sku["id"])
        self.qty_spin.setValue(1)
        self.customer_input.clear()
        self.refresh_data()
        self.select_sku_by_id(sku_id)

        self._set_status(
            f"Sale #{result['sale_id']} recorded: ₹{result['total_amount']:,.2f} ({payment_mode.upper()}) • "
            f"Sealed: {result['sealed_bottles_after']}, Open: {result['open_ml_after']} ml.",
            "success",
        )
        self.data_changed.emit()
        self.scanner_input.setFocus()
        return result

    # ------------------------------------------------------------------
    # Returns, Cancellations & Atomic Replacements
    # ------------------------------------------------------------------
    def _selected_recent_sale(self) -> dict[str, Any] | None:
        rows = self.recent_sales_table.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        return self._recent_sales[idx] if 0 <= idx < len(self._recent_sales) else None

    def perform_void_sale(
        self,
        sale_id: int,
        reason: str,
        *,
        restock: bool = True,
        admin_override: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        try:
            res = void_sale(
                self.conn,
                self.session,
                sale_id=sale_id,
                reason=reason,
                restock=restock,
                admin_override=admin_override,
            )
        except AdminOverrideRequiredError:
            raise
        except (SaleAlreadyReversedError, ValueError) as exc:
            self._set_status(str(exc), "error")
            return None

        self.refresh_data()
        stock_txt = "Restocked to shelf" if res["restocked"] else "Logged as wastage"
        msg = f"Sale #{sale_id} VOIDED ({reason}) • Refund ₹{res['refund_amount']:,.2f} • {stock_txt}."
        self.settlement_banner.setText(msg)
        self.settlement_banner.setVisible(True)
        self._set_status(msg, "success")
        self.data_changed.emit()
        return res

    def perform_replace_sale(
        self,
        original_sale_id: int,
        new_sku_id: int,
        new_pour_ml: int,
        new_quantity: int = 1,
        *,
        new_payment_mode: str | None = None,
        reason: str = "Customer Changed Mind",
        restock_original: bool = True,
        admin_override: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        try:
            res = replace_sale(
                self.conn,
                self.session,
                original_sale_id=original_sale_id,
                new_sku_id=new_sku_id,
                new_pour_ml=new_pour_ml,
                new_quantity=new_quantity,
                new_payment_mode=new_payment_mode,
                reason=reason,
                restock_original=restock_original,
                admin_override=admin_override,
            )
        except AdminOverrideRequiredError:
            raise
        except (SaleAlreadyReversedError, InventoryError, ValueError) as exc:
            self._set_status(str(exc), "error")
            return None

        self.refresh_data()
        banner = f"Sale #{original_sale_id} -> #{res['new_sale_id']}: {res['settlement_message']}"
        self.settlement_banner.setText(banner)
        self.settlement_banner.setVisible(True)
        self._set_status(banner, "success")
        self.data_changed.emit()
        return res

    def _on_cancel_sale_clicked(self) -> None:
        sale = self._selected_recent_sale()
        if sale is None:
            self._set_status("Select a sale row from Today's Recent Sales first.", "error")
            return
        if str(sale["status"]) != "active":
            self._set_status(f"Sale #{sale['id']} is already {sale['status']}.", "error")
            return

        dlg = CancelSaleDialog(sale, parent=self)
        if dlg.exec_() != QDialog.Accepted:
            return
        reason = dlg.reason_combo.currentText()
        restock = dlg.restock_checkbox.isChecked()

        try:
            self.perform_void_sale(int(sale["id"]), reason, restock=restock)
        except AdminOverrideRequiredError as exc:
            ov = _AdminOverrideDialog(str(exc), parent=self)
            if ov.exec_() != QDialog.Accepted:
                return
            try:
                self.perform_void_sale(
                    int(sale["id"]),
                    reason,
                    restock=restock,
                    admin_override=(ov.username_input.text().strip(), ov.password_input.text()),
                )
            except AdminOverrideRequiredError as ov_err:
                self._set_status(str(ov_err), "error")

    def _on_replace_sale_clicked(self) -> None:
        sale = self._selected_recent_sale()
        if sale is None:
            self._set_status("Select a sale row from Today's Recent Sales first.", "error")
            return
        if str(sale["status"]) != "active":
            self._set_status(f"Sale #{sale['id']} is already {sale['status']}.", "error")
            return

        dlg = ReplaceSaleDialog(self.conn, sale, self._all_skus, parent=self)
        if dlg.exec_() != QDialog.Accepted:
            return
        pour_data = dlg.pour_combo.currentData()
        if not pour_data:
            self._set_status("Selected replacement SKU has no active priced pour.", "error")
            return

        new_sku_id = int(dlg.sku_combo.currentData())
        new_pour_ml = int(pour_data[0])
        new_qty = dlg.qty_spin.value()
        new_mode = dlg.payment_combo.currentText()
        reason = dlg.reason_combo.currentText()
        restock_orig = dlg.restock_checkbox.isChecked()

        try:
            self.perform_replace_sale(
                int(sale["id"]),
                new_sku_id,
                new_pour_ml,
                new_qty,
                new_payment_mode=new_mode,
                reason=reason,
                restock_original=restock_orig,
            )
        except AdminOverrideRequiredError as exc:
            ov = _AdminOverrideDialog(str(exc), parent=self)
            if ov.exec_() != QDialog.Accepted:
                return
            try:
                self.perform_replace_sale(
                    int(sale["id"]),
                    new_sku_id,
                    new_pour_ml,
                    new_qty,
                    new_payment_mode=new_mode,
                    reason=reason,
                    restock_original=restock_orig,
                    admin_override=(ov.username_input.text().strip(), ov.password_input.text()),
                )
            except AdminOverrideRequiredError as ov_err:
                self._set_status(str(ov_err), "error")

    def _refresh_recent_sales(self) -> None:
        rows = self.conn.execute(
            """
            SELECT sa.id, sa.sold_at, sa.sku_id, sk.brand_name, sa.pour_ml, sa.quantity,
                   sa.total_amount, sa.payment_mode, sa.tag_code, sa.status
            FROM sales sa
            JOIN skus sk ON sk.id = sa.sku_id
            WHERE substr(sa.sold_at, 1, 10) = strftime('%Y-%m-%d', 'now')
            ORDER BY sa.id DESC
            LIMIT 30;
            """
        ).fetchall()
        self._recent_sales = [dict(r) for r in rows]
        self.recent_sales_table.setRowCount(len(self._recent_sales))
        for r_idx, row in enumerate(self._recent_sales):
            time_str = str(row["sold_at"])[11:19]
            status_txt = str(row["status"]).upper()
            vals = [
                time_str,
                str(row["brand_name"]),
                str(row["pour_ml"]),
                str(row["quantity"]),
                f"₹{float(row['total_amount']):,.2f}",
                str(row["payment_mode"]).upper(),
                str(row["tag_code"] or "—"),
                status_txt,
            ]
            # Muted Portwell editorial status colors
            bg_color = None
            fg_color = None
            if status_txt == "ACTIVE":
                bg_color = QColor("#DCE0CB")
                fg_color = QColor("#363E1D")
            elif status_txt == "VOIDED":
                bg_color = QColor("#EED6D1")
                fg_color = QColor("#7A2016")
            elif status_txt == "REPLACED":
                bg_color = QColor("#E8DFC8")
                fg_color = QColor("#5C4414")

            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, int(row["id"]))
                if c_idx == 7 and bg_color is not None and fg_color is not None:
                    item.setBackground(bg_color)
                    item.setForeground(fg_color)
                elif status_txt in ("VOIDED", "REPLACED") and bg_color is not None:
                    item.setBackground(bg_color)
                self.recent_sales_table.setItem(r_idx, c_idx, item)
