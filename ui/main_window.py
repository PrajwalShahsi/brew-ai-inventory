"""Main PyQt5 application window — Portwell Editorial sidebar, top header, RBAC & idle auto-lock."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sqlite3

from PyQt5.QtCore import QEvent, QObject, QTimer
from PyQt5.QtGui import QCloseEvent
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.auth import AuthSession
from core.db import get_connection
from core.local_ai import LlamaServerManager
from core.paths import get_db_path
from core.scanner_manager import DualScannerManager
from ui.analytics_ai_tab import AnalyticsAITab
from ui.billing_tab import BillingTab
from ui.components import BottleGlassLogoWidget, StatusPillLabel, create_bottle_glass_icon
from ui.inventory_tab import InventoryTab
from ui.ledger_reports_tab import LedgerReportsTab
from ui.login_dialog import LoginWidget
from ui.security_dialog import SecurityDialog

ADMIN_IDLE_TIMEOUT_MS = 300_000

_PAGE_TITLES: dict[str, str] = {
    "billing": "COUNTER BILLING",
    "inventory": "STOCK & KSBCL",
    "ledger": "LEDGER & STATEMENTS",
    "analytics": "OVERVIEW & AI",
}


class _ActivityFilter(QObject):
    """Lightweight event filter resetting Admin idle auto-lock timer on mouse/key activity."""

    _ACTIVITY_EVENTS = frozenset(
        {
            QEvent.MouseMove,
            QEvent.MouseButtonPress,
            QEvent.KeyPress,
            QEvent.Wheel,
        }
    )

    def __init__(self, on_activity, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._on_activity = on_activity

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() in self._ACTIVITY_EVENTS:
            self._on_activity()
        return False


class MainWindow(QMainWindow):
    """Top-level desktop window for Yellappa Bar."""

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        db_path: Path | None = None,
        llm_manager: LlamaServerManager | None = None,
        scanner_manager: DualScannerManager | None = None,
        admin_idle_timeout_ms: int = ADMIN_IDLE_TIMEOUT_MS,
        enforce_shift_lock: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Yellappa Bar")
        self.setWindowIcon(create_bottle_glass_icon(64))
        self.setMinimumSize(960, 640)
        self.resize(1280, 720)

        self.db_path: Path = Path(db_path) if db_path is not None else get_db_path()
        self._owns_conn = conn is None
        self.conn: sqlite3.Connection = conn if conn is not None else get_connection(self.db_path)
        self.llm_manager: LlamaServerManager = llm_manager or LlamaServerManager()
        self.scanner_manager: DualScannerManager = scanner_manager or DualScannerManager()
        self.admin_idle_timeout_ms: int = max(10, int(admin_idle_timeout_ms))
        self._enforce_shift_lock: bool = (
            (conn is None) if enforce_shift_lock is None else bool(enforce_shift_lock)
        )
        self.session: AuthSession | None = None

        self.billing_tab: BillingTab | None = None
        self.inventory_tab: InventoryTab | None = None
        self.ledger_tab: LedgerReportsTab | None = None
        self.analytics_tab: AnalyticsAITab | None = None
        self.security_btn: QPushButton | None = None
        self.page_title_label: QLabel | None = None
        self.header_date_label: QLabel | None = None
        self.nav_buttons: dict[str, QPushButton] = {}

        # Admin Idle Auto-Lock Timer + QApplication Activity Filter
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.timeout.connect(self._on_admin_idle_timeout)

        self._activity_filter = _ActivityFilter(self._reset_admin_idle_timer, parent=self)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self._activity_filter)

        self.root_stack = QStackedWidget()
        self.setCentralWidget(self.root_stack)

        # Page 0: Login screen
        self.login_widget = LoginWidget(self.conn, parent=self)
        self.login_widget.login_succeeded.connect(self.on_login_succeeded)
        self.root_stack.addWidget(self.login_widget)

        self.workspace_container: QWidget | None = None

    def _reset_admin_idle_timer(self) -> None:
        if self.session is not None and self.session.is_admin:
            self._idle_timer.start(self.admin_idle_timeout_ms)

    def _on_admin_idle_timeout(self) -> None:
        if self.session is None or not self.session.is_admin:
            return
        try:
            self.llm_manager.stop()
        except Exception:
            pass
        self.logout(notice="Admin session locked automatically after inactivity.")

    def on_login_succeeded(self, session: AuthSession) -> None:
        """Build the authenticated Portwell workspace strictly enforcing Admin vs Cashier RBAC."""
        self.session = session
        self._teardown_workspace()

        workspace = QWidget()
        ws_layout = QHBoxLayout(workspace)
        ws_layout.setContentsMargins(0, 0, 0, 0)
        ws_layout.setSpacing(0)

        # Left Navigation Sidebar (205px, #ECE7DC, 1px solid #2B3B4E right border)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(205)
        sb_layout = QVBoxLayout(sidebar)
        sb_layout.setContentsMargins(14, 16, 14, 14)
        sb_layout.setSpacing(8)

        # Bottle & Glass brand mark
        brand_row = QHBoxLayout()
        brand_row.setSpacing(8)
        self.brand_logo = BottleGlassLogoWidget(size=36, dark_bg=False, parent=sidebar)
        brand_text_col = QVBoxLayout()
        brand_text_col.setSpacing(1)
        self.brand_title_label = QLabel("YELLAPPA BAR")
        self.brand_title_label.setObjectName("brandTitle")
        brand_sub = QLabel("COUNTER & LEDGER")
        brand_sub.setObjectName("brandSubtitle")
        brand_text_col.addWidget(self.brand_title_label)
        brand_text_col.addWidget(brand_sub)
        brand_row.addWidget(self.brand_logo)
        brand_row.addLayout(brand_text_col)
        brand_row.addStretch(1)
        sb_layout.addLayout(brand_row)

        divider_top = QFrame()
        divider_top.setFixedHeight(1)
        divider_top.setStyleSheet("background-color: #BFB8A8; border: none;")
        sb_layout.addWidget(divider_top)
        sb_layout.addSpacing(4)

        self.tab_stack = QStackedWidget()
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons = {}

        # Tab 1: Counter Billing (Cashier & Admin)
        self.billing_tab = BillingTab(
            self.conn,
            session,
            scanner_manager=self.scanner_manager,
            enforce_shift_lock=self._enforce_shift_lock,
            parent=workspace,
        )
        self.billing_tab.shift_closed_logout.connect(
            lambda: self.logout(notice="Shift closed and cash handover recorded. Signed out safely.")
        )
        self._register_nav_tab("billing", "COUNTER BILLING", self.billing_tab, sb_layout)

        # Tab 2: Stock & KSBCL (Admin full write; Cashier read-only stock)
        self.inventory_tab = InventoryTab(
            self.conn, session, llm_manager=self.llm_manager, parent=workspace
        )
        inv_label = "STOCK & KSBCL" if session.is_admin else "STOCK LOOKUP"
        self._register_nav_tab("inventory", inv_label, self.inventory_tab, sb_layout)

        # Tab 3: Ledger & Statements
        self.ledger_tab = LedgerReportsTab(
            self.conn, session, db_path=self.db_path, parent=workspace
        )
        led_label = "LEDGER & REPORTS" if session.is_admin else "WATER & SUPPLIES"
        self._register_nav_tab("ledger", led_label, self.ledger_tab, sb_layout)

        # Tab 4: Executive Overview & AI (STRICTLY Admin Only)
        if session.is_admin:
            self.analytics_tab = AnalyticsAITab(
                self.conn,
                session,
                llm_manager=self.llm_manager,
                db_path=self.db_path,
                parent=workspace,
            )
            self._register_nav_tab("analytics", "OVERVIEW & AI", self.analytics_tab, sb_layout)
        else:
            self.analytics_tab = None

        self.billing_tab.data_changed.connect(self._sync_all_tabs)
        self.inventory_tab.data_changed.connect(self._sync_all_tabs)
        self.ledger_tab.data_changed.connect(self._sync_all_tabs)

        sb_layout.addStretch(1)

        divider_btm = QFrame()
        divider_btm.setFixedHeight(1)
        divider_btm.setStyleSheet("background-color: #BFB8A8; border: none;")
        sb_layout.addWidget(divider_btm)

        # Compact User Block (Username + Role Badge)
        user_card = QFrame()
        user_card.setStyleSheet(
            "QFrame { background-color: #F5F2EA; border: 1px solid #2B3B4E; border-radius: 3px; }"
        )
        uc_layout = QHBoxLayout(user_card)
        uc_layout.setContentsMargins(8, 6, 8, 6)
        self.user_badge_label = QLabel(session.username)
        self.user_badge_label.setStyleSheet(
            "color: #162334; font-weight: 800; font-size: 12px; background: transparent; border: none;"
        )
        role_pill = StatusPillLabel(
            session.role.upper(),
            variant="info" if session.is_admin else "success",
            parent=user_card,
        )
        uc_layout.addWidget(self.user_badge_label, 1)
        uc_layout.addWidget(role_pill)
        sb_layout.addWidget(user_card)

        # Admin-only Security & Users button (outside nav_buttons dict for RBAC contract)
        if session.is_admin:
            self.security_btn = QPushButton("Security & Users")
            self.security_btn.setObjectName("navButton")
            self.security_btn.clicked.connect(self.open_security_dialog)
            sb_layout.addWidget(self.security_btn)
        else:
            self.security_btn = None

        self.logout_btn = QPushButton("Logout")
        self.logout_btn.setObjectName("logoutButton")
        self.logout_btn.clicked.connect(lambda: self.logout())
        sb_layout.addWidget(self.logout_btn)

        # Right Column: Minimal 50px Editorial Header Bar + Active Tab Stack
        right_col = QWidget()
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        header_bar = QFrame()
        header_bar.setObjectName("topHeaderBar")
        header_bar.setFixedHeight(50)
        hb_layout = QHBoxLayout(header_bar)
        hb_layout.setContentsMargins(16, 0, 16, 0)

        self.page_title_label = QLabel("COUNTER BILLING")
        self.page_title_label.setObjectName("pageTitle")
        self.header_date_label = QLabel(datetime.now().strftime("%A, %d %b %Y").upper())
        self.header_date_label.setObjectName("headerDate")

        hb_layout.addWidget(self.page_title_label)
        hb_layout.addStretch(1)
        hb_layout.addWidget(self.header_date_label)

        right_layout.addWidget(header_bar)
        right_layout.addWidget(self.tab_stack, 1)

        ws_layout.addWidget(sidebar)
        ws_layout.addWidget(right_col, 1)

        self.workspace_container = workspace
        self.root_stack.addWidget(workspace)
        self.root_stack.setCurrentWidget(workspace)

        self.select_tab("billing")
        if session.is_admin:
            self._idle_timer.start(self.admin_idle_timeout_ms)
        else:
            self._idle_timer.stop()

    def open_security_dialog(self) -> SecurityDialog | None:
        if self.session is None or not self.session.is_admin:
            return None
        dlg = SecurityDialog(self.conn, self.session, parent=self)
        dlg.exec_()
        return dlg

    def _register_nav_tab(
        self,
        key: str,
        label: str,
        widget: QWidget,
        sb_layout: QVBoxLayout,
    ) -> None:
        idx = self.tab_stack.addWidget(widget)
        btn = QPushButton(label)
        btn.setObjectName("navButton")
        btn.setCheckable(True)
        btn.clicked.connect(lambda _checked, i=idx, k=key: self._activate_tab_index(i, k))
        self.nav_group.addButton(btn)
        self.nav_buttons[key] = btn
        sb_layout.addWidget(btn)

    def _activate_tab_index(self, idx: int, key: str) -> None:
        self.tab_stack.setCurrentIndex(idx)
        if self.page_title_label is not None:
            self.page_title_label.setText(_PAGE_TITLES.get(key, key.upper()))
        if key == "billing" and self.billing_tab is not None:
            if self.billing_tab.scanner_input.isEnabled():
                self.billing_tab.scanner_input.setFocus()
        elif key == "analytics" and self.analytics_tab is not None:
            self.analytics_tab.refresh_charts()
            self.analytics_tab.refresh_ai_status()

    def select_tab(self, key: str) -> bool:
        btn = self.nav_buttons.get(key)
        if btn is None:
            return False
        btn.click()
        return True

    def _sync_all_tabs(self) -> None:
        if self.billing_tab is not None:
            self.billing_tab.refresh_data()
        if self.inventory_tab is not None:
            self.inventory_tab.refresh_data()
        if self.ledger_tab is not None:
            self.ledger_tab.refresh_data()
        if self.analytics_tab is not None:
            self.analytics_tab.refresh_charts()

    def _teardown_workspace(self) -> None:
        if self.inventory_tab is not None:
            self.inventory_tab.wait_for_workers()
        if self.analytics_tab is not None:
            self.analytics_tab.wait_for_workers()
        if self.workspace_container is not None:
            self.root_stack.removeWidget(self.workspace_container)
            self.workspace_container.deleteLater()
            self.workspace_container = None
        self.billing_tab = None
        self.inventory_tab = None
        self.ledger_tab = None
        self.analytics_tab = None
        self.security_btn = None
        self.page_title_label = None
        self.header_date_label = None
        self.nav_buttons = {}

    def logout(self, notice: str | None = None) -> None:
        """Log out current user cleanly, stop idle timer, and return to the Login screen."""
        self._idle_timer.stop()
        self.session = None
        self._teardown_workspace()
        self.login_widget.reset_form()
        if notice:
            self.login_widget.error_label.setText(notice)
            self.login_widget.error_label.setVisible(True)
        self.root_stack.setCurrentWidget(self.login_widget)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Stop idle timer, dual scanners, local AI subprocess, workers, and owned SQLite connection."""
        self._idle_timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self._activity_filter)
        if self.inventory_tab is not None:
            self.inventory_tab.wait_for_workers()
        if self.analytics_tab is not None:
            self.analytics_tab.wait_for_workers()
        try:
            self.scanner_manager.stop()
        except Exception:
            pass
        try:
            self.llm_manager.stop()
        except Exception:
            pass
        if self._owns_conn and self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        event.accept()
