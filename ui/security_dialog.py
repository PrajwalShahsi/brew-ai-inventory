"""Admin-only Users, Password Management, and Cashier Shift Audit dialog."""

from __future__ import annotations

import sqlite3
from typing import Any

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.auth import (
    AuthSession,
    PermissionDeniedError,
    change_password,
    create_user,
    list_users,
    set_user_active,
)
from core.returns_engine import list_reversals
from core.shift_engine import list_shifts


class SecurityDialog(QDialog):
    """Admin-only dialog for managing local users, passwords, and shift variance audits."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        session: AuthSession,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conn = conn
        self.session = session
        self._users: list[dict[str, Any]] = []
        self._shifts: list[dict[str, Any]] = []
        self._reversals: list[dict[str, Any]] = []

        self.setWindowTitle("Yellappa Bar — Security, Users & Shift Audit (Admin Only)")
        self.setMinimumSize(760, 480)

        self._build_ui()
        self.refresh_all()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.status_label = QLabel("")
        self.status_label.setObjectName("infoBanner")
        self.status_label.setVisible(False)
        root.addWidget(self.status_label)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs)

        # Tab 1: Users & Passwords
        users_tab = QWidget()
        u_layout = QVBoxLayout(users_tab)
        u_layout.setSpacing(8)

        create_box = QGroupBox("Create New Account")
        c_row = QHBoxLayout(create_box)
        self.new_username_input = QLineEdit()
        self.new_username_input.setPlaceholderText("Username (e.g. cashier1)")
        self.new_password_input = QLineEdit()
        self.new_password_input.setEchoMode(QLineEdit.Password)
        self.new_password_input.setPlaceholderText("Password")
        self.new_role_combo = QComboBox()
        self.new_role_combo.addItems(["cashier", "admin"])
        self.create_user_btn = QPushButton("Create User")
        self.create_user_btn.setObjectName("primaryBtn")
        self.create_user_btn.clicked.connect(self.handle_create_user)

        c_row.addWidget(self.new_username_input, 2)
        c_row.addWidget(self.new_password_input, 2)
        c_row.addWidget(self.new_role_combo, 1)
        c_row.addWidget(self.create_user_btn)
        u_layout.addWidget(create_box)

        self.users_table = QTableWidget(0, 5)
        self.users_table.setHorizontalHeaderLabels(
            ["ID", "Username", "Role", "Status", "Created At"]
        )
        self.users_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.users_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.users_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.users_table.setAlternatingRowColors(True)
        self.users_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.users_table.verticalHeader().setVisible(False)
        u_layout.addWidget(self.users_table)

        u_actions = QHBoxLayout()
        self.reset_pw_btn = QPushButton("Reset Selected Password")
        self.reset_pw_btn.clicked.connect(self._prompt_reset_password)
        self.toggle_active_btn = QPushButton("Activate / Deactivate User")
        self.toggle_active_btn.clicked.connect(self.handle_toggle_selected_user)
        u_actions.addWidget(self.reset_pw_btn)
        u_actions.addWidget(self.toggle_active_btn)
        u_actions.addStretch(1)
        u_layout.addLayout(u_actions)

        self.tabs.addTab(users_tab, "Users & Passwords")

        # Tab 2: Cashier Shift Audit & Cash Variance
        shifts_tab = QWidget()
        s_layout = QVBoxLayout(shifts_tab)
        s_layout.setSpacing(8)

        self.shifts_table = QTableWidget(0, 10)
        self.shifts_table.setHorizontalHeaderLabels(
            [
                "Shift #",
                "Cashier",
                "Opened",
                "Closed",
                "Opening (₹)",
                "Expected (₹)",
                "Actual (₹)",
                "Variance (₹)",
                "UPI / Card / Credit",
                "Status",
            ]
        )
        self.shifts_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.shifts_table.setAlternatingRowColors(True)
        self.shifts_table.horizontalHeader().setSectionResizeMode(8, QHeaderView.Stretch)
        self.shifts_table.verticalHeader().setVisible(False)
        s_layout.addWidget(self.shifts_table)

        refresh_row = QHBoxLayout()
        refresh_btn = QPushButton("Refresh Shift Audit")
        refresh_btn.clicked.connect(self.refresh_all)
        refresh_row.addStretch(1)
        refresh_row.addWidget(refresh_btn)
        s_layout.addLayout(refresh_row)

        self.tabs.addTab(shifts_tab, "Shift Audit & Cash Variance")

        # Tab 3: Voids & Replacements Audit
        reversals_tab = QWidget()
        r_layout = QVBoxLayout(reversals_tab)
        r_layout.setSpacing(8)

        self.reversals_table = QTableWidget(0, 9)
        self.reversals_table.setHorizontalHeaderLabels(
            [
                "Date",
                "Bill / Sale",
                "Brand / ML",
                "Status",
                "Reason",
                "Stock",
                "Amount (₹)",
                "Cashier",
                "Authorized By",
            ]
        )
        self.reversals_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.reversals_table.setAlternatingRowColors(True)
        self.reversals_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.reversals_table.verticalHeader().setVisible(False)
        r_layout.addWidget(self.reversals_table)

        rev_refresh_row = QHBoxLayout()
        rev_refresh_btn = QPushButton("Refresh Reversals Audit")
        rev_refresh_btn.clicked.connect(self.refresh_all)
        rev_refresh_row.addStretch(1)
        rev_refresh_row.addWidget(rev_refresh_btn)
        r_layout.addLayout(rev_refresh_row)

        self.tabs.addTab(reversals_tab, "Voids & Replacements Audit")

        close_row = QHBoxLayout()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        close_row.addStretch(1)
        close_row.addWidget(close_btn)
        root.addLayout(close_row)

    def _set_status(self, message: str, kind: str = "info") -> None:
        obj_map = {"info": "infoBanner", "success": "successBanner", "error": "errorBanner"}
        self.status_label.setObjectName(obj_map.get(kind, "infoBanner"))
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))

    def refresh_all(self) -> None:
        try:
            self._users = list_users(self.conn, self.session)
            self._shifts = list_shifts(self.conn, self.session, limit=100)
            self._reversals = list_reversals(self.conn, self.session, limit=100)
        except PermissionDeniedError as exc:
            self._set_status(str(exc), "error")
            return

        self.users_table.setRowCount(len(self._users))
        for r_idx, u in enumerate(self._users):
            vals = [
                str(u["id"]),
                str(u["username"]),
                str(u["role"]).upper(),
                "ACTIVE" if int(u["is_active"]) else "DISABLED",
                str(u["created_at"])[:19],
            ]
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, int(u["id"]))
                self.users_table.setItem(r_idx, c_idx, item)

        self.shifts_table.setRowCount(len(self._shifts))
        for r_idx, sh in enumerate(self._shifts):
            actual_txt = "—" if sh["actual_cash"] is None else f"₹{float(sh['actual_cash']):,.2f}"
            var_val = sh["cash_variance"]
            if var_val is None:
                var_txt = "—"
            else:
                vf = float(var_val)
                var_txt = f"{'-' if vf < 0 else '+'}₹{abs(vf):,.2f}" if vf != 0 else "₹0.00"
            digital_txt = (
                f"UPI ₹{float(sh['upi_total']):,.0f} | "
                f"Card ₹{float(sh['card_total']):,.0f} | "
                f"Credit ₹{float(sh['credit_total']):,.0f}"
            )
            vals = [
                str(sh["id"]),
                str(sh["cashier_username"]),
                str(sh["opened_at"])[:16].replace("T", " "),
                str(sh["closed_at"])[:16].replace("T", " ") if sh["closed_at"] else "OPEN",
                f"₹{float(sh['opening_cash']):,.2f}",
                f"₹{float(sh['expected_cash']):,.2f}",
                actual_txt,
                var_txt,
                digital_txt,
                str(sh["status"]).upper(),
            ]
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if c_idx == 7 and var_val is not None:
                    if float(var_val) < 0:
                        item.setBackground(QColor("#EED6D1"))
                        item.setForeground(QColor("#7A2016"))
                    elif float(var_val) == 0:
                        item.setBackground(QColor("#DCE0CB"))
                        item.setForeground(QColor("#363E1D"))
                    else:
                        item.setBackground(QColor("#E8DFC8"))
                        item.setForeground(QColor("#5C4414"))
                self.shifts_table.setItem(r_idx, c_idx, item)

        self.reversals_table.setRowCount(len(self._reversals))
        for r_idx, rev in enumerate(self._reversals):
            date_txt = str(rev.get("reversed_at") or rev["sold_at"])[:16].replace("T", " ")
            bill_txt = str(rev["bill_no"]) if rev.get("bill_no") else f"#{rev['sale_id']}"
            brand_txt = f"{rev['original_brand']} ({rev['pour_ml']}ml x {rev['quantity']})"
            if rev.get("replacement_brand"):
                brand_txt += f" -> {rev['replacement_brand']}"
            status_txt = str(rev["status"]).upper()
            stock_txt = "Restocked" if int(rev["restocked"]) else "Wastage"
            vals = [
                date_txt,
                bill_txt,
                brand_txt,
                status_txt,
                str(rev.get("void_reason") or "—"),
                stock_txt,
                f"₹{float(rev['original_amount']):,.2f}",
                str(rev.get("cashier_username") or "—"),
                str(rev.get("authorizer_username") or "—"),
            ]
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if c_idx == 3:
                    if status_txt == "VOIDED":
                        item.setBackground(QColor("#EED6D1"))
                        item.setForeground(QColor("#7A2016"))
                    else:
                        item.setBackground(QColor("#E8DFC8"))
                        item.setForeground(QColor("#5C4414"))
                elif c_idx == 5 and stock_txt == "Wastage":
                    item.setBackground(QColor("#EED6D1"))
                    item.setForeground(QColor("#7A2016"))
                self.reversals_table.setItem(r_idx, c_idx, item)

    def _selected_user(self) -> dict[str, Any] | None:
        rows = self.users_table.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        return self._users[idx] if 0 <= idx < len(self._users) else None

    def handle_create_user(self) -> int | None:
        try:
            uid = create_user(
                self.conn,
                self.session,
                username=self.new_username_input.text().strip(),
                password=self.new_password_input.text(),
                role=self.new_role_combo.currentText(),
            )
        except Exception as exc:
            self._set_status(str(exc), "error")
            return None

        self.new_username_input.clear()
        self.new_password_input.clear()
        self.refresh_all()
        self._set_status(f"Created user account #{uid}.", "success")
        return uid

    def _prompt_reset_password(self) -> None:
        user = self._selected_user()
        if user is None:
            self._set_status("Select a user row first.", "error")
            return
        new_pw, ok = QInputDialog.getText(
            self,
            "Reset Password",
            f"Enter new password for {user['username']}:",
            QLineEdit.Password,
        )
        if not ok or not new_pw:
            return
        try:
            change_password(self.conn, self.session, int(user["id"]), new_pw)
        except Exception as exc:
            self._set_status(str(exc), "error")
            return
        self._set_status(f"Password updated for {user['username']}.", "success")

    def handle_toggle_selected_user(self) -> None:
        user = self._selected_user()
        if user is None:
            self._set_status("Select a user row first.", "error")
            return
        new_state = not bool(int(user["is_active"]))
        try:
            updated = set_user_active(self.conn, self.session, int(user["id"]), new_state)
        except Exception as exc:
            self._set_status(str(exc), "error")
            return
        self.refresh_all()
        state_lbl = "activated" if updated["is_active"] else "deactivated"
        self._set_status(f"User {updated['username']} {state_lbl}.", "success")
