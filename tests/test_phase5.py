"""Comprehensive Phase 5 test suite: 10-col KSBCL Indent Confirmation, Shift Lock, Dual Async Scanners, Admin Auto-Lock & OS Lockdown."""

from __future__ import annotations

import ast
from contextlib import closing
import os
from pathlib import Path
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt5.QtWidgets import QApplication
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    PermissionDeniedError,
    authenticate,
    change_password,
    create_user,
    ensure_default_users,
    list_users,
    set_user_active,
)
from core.db import get_connection, init_db
from core.inventory_engine import (
    KSBCL_DEFAULT_PACK_SIZES,
    add_sku,
    add_stock,
    get_sku,
    record_sale,
    set_price,
)
from core.ksbcl_parser import (
    commit_staged_invoice,
    get_pending_shortages,
    parse_ksbcl_pdf,
    stage_ksbcl_invoice,
)
from core.local_ai import LlamaServerManager, LocalAIUnavailableError
from core.paths import ENV_DATA_DIR, get_project_root
from core.scanner_manager import DualScannerManager
from core.shift_engine import ShiftError, close_shift, get_active_shift, list_shifts, open_shift
from ui.main_window import MainWindow
from ui.security_dialog import SecurityDialog


class _MockOfflineLLM(LlamaServerManager):
    def __init__(self) -> None:
        super().__init__()
        self.stop_called_count = 0

    def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
        raise LocalAIUnavailableError("Mock offline LLM")

    def stop(self) -> None:
        self.stop_called_count += 1
        super().stop()


def _generate_10col_ksbcl_indent_pdf(pdf_path: Path) -> Path:
    """Generate a realistic 10-column Karnataka KSBCL Indent Confirmation Report PDF."""
    styles = getSampleStyleSheet()
    story = [
        Paragraph("<b>KARNATAKA STATE BEVERAGES CORPORATION LIMITED</b>", styles["Title"]),
        Paragraph(
            "Sales Indent No: IND/KA/2026/99210 &nbsp;&nbsp; Indent Date: 28-11-2026<br/>"
            "Depot: Bengaluru Urban • Licensee: Yashaswi Bar &amp; Restaurant",
            styles["Normal"],
        ),
        Spacer(1, 6),
    ]

    table_data = [
        [
            "SR NO",
            "ITEM NAME",
            "ITEM CODE",
            "RATE\n(PER CB)",
            "INDENT\nCBS",
            "INDENT\nBTLS",
            "INDENT\nAMOUNT",
            "CNF\nCBS",
            "CNF\nBTLS",
            "CNF\nAMOUNT",
        ],
        [
            "1",
            "McDowell's No.1 Whisky 1000ML×9P.Btls",
            "002404\n502404",
            "4457.0\n3",
            "3",
            "0",
            "13371.09",
            "1",
            "0",
            "4457.0\n3",
        ],
        [
            "2",
            "Mansion House Brandy 250MLx36Btls",
            "004120",
            "5200.00",
            "10",
            "0",
            "52000.00",
            "5",
            "0",
            "26000.00",
        ],
        [
            "3",
            "Bagpiper Deluxe Whisky-Tetra Pack(40%) 100ML",
            "009811",
            "4100.00",
            "4",
            "0",
            "16400.00",
            "4",
            "0",
            "16400.00",
        ],
        [
            "4",
            "Kingfisher Strong Premium Beer 650ML",
            "001102",
            "2023.07",
            "500",
            "0",
            "10115\n38.06",
            "500",
            "0",
            "10115\n38.06",
        ],
        [
            "TOTAL",
            "",
            "",
            "",
            "517",
            "0",
            "1093309.15",
            "510",
            "0",
            "1058395.09",
        ],
    ]

    tbl = Table(
        table_data,
        colWidths=[
            14 * mm,
            78 * mm,
            24 * mm,
            24 * mm,
            18 * mm,
            18 * mm,
            26 * mm,
            16 * mm,
            16 * mm,
            26 * mm,
        ],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                ("TEXTCOLOR", (0, 1), (-1, 2), colors.red),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
            ]
        )
    )
    story.append(tbl)
    SimpleDocTemplate(str(pdf_path), pagesize=landscape(A4)).build(story)
    return pdf_path


def _wait_until(predicate, timeout_sec: float = 3.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    if app is not None:
        app.processEvents()
    assert predicate(), "Timed out waiting for expected Qt state."


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture()
def phase5_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "brew_p5_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    db_file = init_db()
    conn = get_connection(db_file)
    try:
        ensure_default_users(conn)
        admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
        cashier = authenticate(conn, DEFAULT_CASHIER_USERNAME, DEFAULT_CASHIER_PASSWORD)
        assert admin is not None and cashier is not None
        yield conn, admin, cashier, db_file, tmp_path
    finally:
        conn.close()


def test_1_real_10col_ksbcl_indent_confirmation_pdf(phase5_db) -> None:
    """Scenario 1: 10-column KSBCL Indent Confirmation Report parsing, unwrapping, pack sizes & auto-shortages."""
    conn, admin, _cashier, _db_file, tmp_path = phase5_db

    assert KSBCL_DEFAULT_PACK_SIZES[100] == 90
    assert KSBCL_DEFAULT_PACK_SIZES[250] == 36

    pdf_path = _generate_10col_ksbcl_indent_pdf(tmp_path / "ksbcl_indent_10col.pdf")
    parsed = parse_ksbcl_pdf(pdf_path)

    assert parsed["invoice_no"] == "IND/KA/2026/99210"
    assert parsed["invoice_date"] == "2026-11-28"
    # TOTAL footer row ignored -> exactly 4 line items
    assert len(parsed["items"]) == 4

    # Row 1: 1000ML×9P.Btls, stacked code "002404/502404", wrapped rate 4457.03, INDENT=3, CNF=1 -> 18 btls shortage
    r1 = parsed["items"][0]
    assert r1["ksbcl_code"] == "002404/502404"
    assert r1["size_ml"] == 1000
    assert r1["bottles_per_case"] == 9
    assert r1["rate_per_case"] == 4457.03
    assert r1["billed_cases"] == 3
    assert r1["received_cases"] == 1
    assert r1["shortage_bottles"] == 18
    assert r1["shortage_status"] == "pending_delivery"
    assert r1["line_total"] == 4457.03

    # Row 2: 250MLx36Btls, INDENT=10, CNF=5 -> 180 btls shortage
    r2 = parsed["items"][1]
    assert r2["size_ml"] == 250
    assert r2["bottles_per_case"] == 36
    assert r2["billed_cases"] == 10
    assert r2["received_cases"] == 5
    assert r2["shortage_bottles"] == 180
    assert r2["shortage_status"] == "pending_delivery"

    # Row 3: 100ML fallback to 90 bpc, full delivery -> 0 shortage
    r3 = parsed["items"][2]
    assert r3["size_ml"] == 100
    assert r3["bottles_per_case"] == 90
    assert r3["billed_cases"] == 4
    assert r3["received_cases"] == 4
    assert r3["shortage_bottles"] == 0
    assert r3["shortage_status"] == "none"

    # Row 4: 650ML fallback to 12 bpc, wrapped amount 1011538.06
    r4 = parsed["items"][3]
    assert r4["size_ml"] == 650
    assert r4["bottles_per_case"] == 12
    assert r4["line_total"] == 1011538.06
    assert r4["shortage_bottles"] == 0

    # Stage & commit -> received uses CNF quantities and red rows remain pending_delivery shortages
    staged = stage_ksbcl_invoice(conn, admin, pdf_path)
    assert len(staged["items"]) == 4
    assert staged["items"][0]["received_cases"] == 1
    assert staged["items"][0]["shortage_bottles"] == 18
    assert staged["items"][0]["shortage_status"] == "pending_delivery"
    assert staged["items"][1]["received_cases"] == 5
    assert staged["items"][1]["shortage_bottles"] == 180
    assert staged["items"][1]["shortage_status"] == "pending_delivery"

    committed = commit_staged_invoice(conn, admin, staged["id"], auto_create_missing_skus=True)
    # Row 1 received 1*9 = 9 sealed bottles; Row 2 received 5*36 = 180 sealed bottles
    assert committed["items"][0]["total_sealed_after"] == 9
    assert committed["items"][1]["total_sealed_after"] == 180
    assert committed["items"][2]["total_sealed_after"] == 360

    pending = get_pending_shortages(conn)
    assert len(pending) == 2
    assert {p["shortage_bottles"] for p in pending} == {18, 180}


def test_2_cashier_shift_lifecycle_ui_lock_and_variance(qapp, phase5_db) -> None:
    """Scenario 2: Cashier cannot bill before opening shift, opens ₹2,000 float, bills cash+UPI, closes with variance."""
    conn, admin, cashier, db_file, _tmp_path = phase5_db

    sku_id = add_sku(conn, admin, brand_name="Royal Stag", size_ml=750, category="Whisky", barcode="8909991112223")
    add_stock(conn, admin, sku_id, cases=2, loose_bottles=0)
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=300.0)
    set_price(conn, admin, sku_id, pour_ml=750, selling_price=1100.0)

    llm = _MockOfflineLLM()
    # Launch MainWindow just like main.py (db_path only -> enforces cashier shift lock)
    win = MainWindow(db_path=db_file, llm_manager=llm)
    try:
        win.login_widget.username_input.setText(DEFAULT_CASHIER_USERNAME)
        win.login_widget.password_input.setText(DEFAULT_CASHIER_PASSWORD)
        assert win.login_widget.attempt_login() is not None
        assert win.billing_tab is not None

        # Before opening shift -> billing UI MUST be disabled
        assert win.billing_tab.is_billing_locked() is True
        assert win.billing_tab.record_sale_btn.isEnabled() is False
        assert win.billing_tab.scanner_input.isEnabled() is False
        assert win.billing_tab.open_tag_btn.isEnabled() is False

        # Open shift with ₹2,000 opening float
        shift = win.billing_tab.open_cashier_shift(2000.0)
        assert shift is not None and shift["status"] == "open"
        assert win.billing_tab.is_billing_locked() is False
        assert win.billing_tab.record_sale_btn.isEnabled() is True
        assert win.billing_tab.scanner_input.isEnabled() is True

        # Opening a second shift while already open raises ShiftError
        with pytest.raises(ShiftError):
            open_shift(win.conn, cashier, 500.0)

        # Record Cash sale (₹600) and UPI sale (₹1,100) via BillingTab
        win.billing_tab.scanner_input.setText("8909991112223")
        win.billing_tab.handle_scanner_input()
        assert win.billing_tab.select_pour_ml(180) is True
        win.billing_tab.qty_spin.setValue(2)
        win.billing_tab.payment_combo.setCurrentText("cash")
        win.billing_tab.record_sale_btn.click()

        assert win.billing_tab.select_pour_ml(750) is True
        win.billing_tab.qty_spin.setValue(1)
        win.billing_tab.payment_combo.setCurrentText("upi")
        win.billing_tab.record_sale_btn.click()

        # Close shift with ₹2,450 counted cash (expected = 2000 + 600 = 2600, variance = -150)
        summary = win.billing_tab.close_cashier_shift(2450.0, notes="Short ₹150 during handover")
        qapp.processEvents()

        assert summary is not None
        assert summary["status"] == "closed"
        assert summary["opening_cash"] == 2000.0
        assert summary["cash_sales"] == 600.0
        assert summary["expected_cash"] == 2600.0
        assert summary["actual_cash"] == 2450.0
        assert summary["cash_variance"] == -150.0
        assert summary["upi_total"] == 1100.0
        assert get_active_shift(conn, cashier.user_id) is None

        # Auto-logged out back to LoginWidget
        assert win.session is None
        assert win.root_stack.currentWidget() is win.login_widget

        # Admin can audit frozen shift record
        shifts = list_shifts(conn, admin)
        assert len(shifts) == 1
        assert shifts[0]["cash_variance"] == -150.0
        assert shifts[0]["expected_cash"] == 2600.0
    finally:
        win.close()
        qapp.processEvents()


def test_3_dual_async_scanner_concurrency_zero_collision(phase5_db) -> None:
    """Scenario 3: 20 simultaneous scans across Lane 1 & Lane 2 + concurrent DB record_sale() with zero lock errors."""
    conn, admin, cashier, db_file, _tmp_path = phase5_db

    sku1 = add_sku(conn, admin, brand_name="Lane1 Whisky", size_ml=750, category="Whisky", barcode="L1-890001")
    sku2 = add_sku(conn, admin, brand_name="Lane2 Beer", size_ml=650, category="Beer", barcode="L2-890002")
    add_stock(conn, admin, sku1, cases=5, loose_bottles=0)  # 60 sealed
    add_stock(conn, admin, sku2, cases=5, loose_bottles=0)  # 60 sealed
    set_price(conn, admin, sku1, pour_ml=750, selling_price=1000.0)
    set_price(conn, admin, sku2, pour_ml=650, selling_price=220.0)

    manager = DualScannerManager(debounce_ms=300)
    try:
        # 1. Verify same-lane debounce blocks immediate duplicate, while cross-lane same-ms succeeds
        assert manager.inject_scan(1, "L1-890001") is True
        assert manager.inject_scan(1, "L1-890001") is False  # debounced on same lane
        assert manager.inject_scan(2, "L1-890001") is True   # different lane NOT blocked!

        # Drain those 2 test items
        while not manager.scan_queue.empty():
            manager.scan_queue.get_nowait()

        # 2. Fire 20 simultaneous scans (10 Lane 1 + 10 Lane 2) + concurrent DB writes from 2 threads
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def _worker(lane_id: int, sku_id: int, pour_ml: int, prefix: str) -> None:
            try:
                with closing(get_connection(db_file)) as thread_conn:
                    barrier.wait(timeout=3.0)
                    for idx in range(10):
                        code = f"{prefix}-{idx:02d}"
                        accepted = manager.inject_scan(lane_id, code)
                        assert accepted is True
                        record_sale(thread_conn, cashier, sku_id, pour_ml=pour_ml, quantity=1, payment_mode="cash")
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(1, sku1, 750, "L1-BARCODE"))
        t2 = threading.Thread(target=_worker, args=(2, sku2, 650, "L2-BARCODE"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert errors == [], f"Concurrent scanner/DB errors: {errors}"

        received_by_lane: dict[int, list[str]] = {1: [], 2: []}
        while not manager.scan_queue.empty():
            lid, code = manager.scan_queue.get_nowait()
            received_by_lane[lid].append(code)

        assert received_by_lane[1] == [f"L1-BARCODE-{i:02d}" for i in range(10)]
        assert received_by_lane[2] == [f"L2-BARCODE-{i:02d}" for i in range(10)]

        # Verify zero lost updates in SQLite (60 - 10 = 50 sealed on both SKUs)
        assert get_sku(conn, sku1)["sealed_bottles"] == 50
        assert get_sku(conn, sku2)["sealed_bottles"] == 50
    finally:
        manager.stop()


def test_4_admin_idle_autolock_and_user_management(qapp, phase5_db) -> None:
    """Scenario 4: User management RBAC, password resets, last-admin guard, and Admin idle auto-lock."""
    conn, admin, cashier, db_file, _tmp_path = phase5_db

    # Cashier blocked from user management
    with pytest.raises(PermissionDeniedError):
        create_user(conn, cashier, "rogue", "pass123", "admin")
    with pytest.raises(PermissionDeniedError):
        list_users(conn, cashier)
    with pytest.raises(PermissionDeniedError):
        set_user_active(conn, cashier, admin.user_id, False)

    # Admin creates Cashier 1 & Cashier 2
    c1_id = create_user(conn, admin, "cashier1", "c1pass!", "cashier")
    c2_id = create_user(conn, admin, "cashier2", "c2pass!", "cashier")
    assert authenticate(conn, "cashier1", "c1pass!") is not None
    assert authenticate(conn, "cashier2", "c2pass!") is not None

    # Cashier can change own password with current password, cannot change another user's
    c1_session = authenticate(conn, "cashier1", "c1pass!")
    assert c1_session is not None
    with pytest.raises(PermissionDeniedError):
        change_password(conn, c1_session, c2_id, "hacked!")
    assert change_password(conn, c1_session, c1_id, "c1newpass!", current_password="c1pass!") is True
    assert authenticate(conn, "cashier1", "c1newpass!") is not None

    # Admin resets Cashier 2 password and deactivates Cashier 2
    assert change_password(conn, admin, c2_id, "adminreset!") is True
    assert authenticate(conn, "cashier2", "adminreset!") is not None
    set_user_active(conn, admin, c2_id, False)
    assert authenticate(conn, "cashier2", "adminreset!") is None

    # Cannot deactivate the last active admin account
    with pytest.raises(ValueError):
        set_user_active(conn, admin, admin.user_id, False)

    # SecurityDialog renders users & shifts cleanly for Admin
    dlg = SecurityDialog(conn, admin)
    assert dlg.users_table.rowCount() >= 4
    dlg.close()

    # Admin Idle Auto-Lock (100ms timeout) stops LLM and returns MainWindow to LoginWidget
    llm = _MockOfflineLLM()
    win = MainWindow(db_path=db_file, llm_manager=llm, admin_idle_timeout_ms=100)
    try:
        win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
        win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
        assert win.login_widget.attempt_login() is not None
        assert win.security_btn is not None
        stops_before = llm.stop_called_count

        _wait_until(lambda: win.session is None and win.root_stack.currentWidget() is win.login_widget, timeout_sec=2.0)

        assert llm.stop_called_count >= stops_before + 1
        assert "inactivity" in win.login_widget.error_label.text().lower()
    finally:
        win.close()
        qapp.processEvents()


def test_5_phase5_privacy_audit_and_linux_lockdown_script() -> None:
    """Scenario 5: Air-gap audit on Phase 5 files + Linux lockdown script & PRE_GOLIVE_CHECKLIST check."""
    root = get_project_root()
    phase5_py = [
        root / "core" / "shift_engine.py",
        root / "core" / "scanner_manager.py",
        root / "ui" / "security_dialog.py",
        root / "ui" / "billing_tab.py",
        root / "ui" / "main_window.py",
    ]

    forbidden_imports = {"flask", "fastapi", "requests"}
    forbidden_patterns = ("0.0.0.0", "cloudflare", "ngrok", "import flask", "import fastapi", "import requests")

    for py_file in phase5_py:
        assert py_file.is_file()
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0].lower() not in forbidden_imports
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0].lower() not in forbidden_imports
        lower_src = src.lower()
        for bad in forbidden_patterns:
            assert bad not in lower_src, f"Forbidden pattern {bad!r} found in {py_file}"

    # Verify Linux Mint setup_linux_mint.sh has LF line endings and lockdown hardening
    setup_sh = root / "linux_deploy" / "setup_linux_mint.sh"
    raw_sh = setup_sh.read_bytes()
    assert b"\r\n" not in raw_sh, "setup_linux_mint.sh must use LF line endings only!"
    sh_text = raw_sh.decode("utf-8")
    assert "--lockdown" in sh_text
    assert "bar_admin" in sh_text
    assert "bar_counter" in sh_text
    assert "dialout" in sh_text
    assert "chmod 700" in sh_text
    assert "50-brew-block-usb-mount.rules" in sh_text

    # Verify PRE_GOLIVE_CHECKLIST.md exists with all 5 key go-live steps
    checklist = root / "PRE_GOLIVE_CHECKLIST.md"
    assert checklist.is_file()
    cl_text = checklist.read_text(encoding="utf-8")
    assert "admin123" in cl_text
    assert "USB-COM" in cl_text
    assert "--lockdown" in cl_text
    assert "KSBCL" in cl_text
    assert "Wi-Fi" in cl_text
