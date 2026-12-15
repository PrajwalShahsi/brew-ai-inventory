"""Comprehensive Phase 5.5 test suite: append-only voids, 4-case stock rollback, atomic replacements, grace window & UI."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import openpyxl
import pdfplumber
import pytest
from PyQt5.QtWidgets import QApplication

from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    authenticate,
    create_user,
    ensure_default_users,
)
from core.db import atomic_transaction, get_connection, init_db
from core.inventory_engine import (
    InsufficientStockError,
    add_sku,
    add_stock,
    get_sku,
    open_tagged_bottle,
    record_sale,
    set_price,
)
from core.ledger_engine import get_monthly_summary
from core.paths import ENV_DATA_DIR
from core.pdf_reports import generate_monthly_excel, generate_monthly_pdf
from core.returns_engine import (
    AdminOverrideRequiredError,
    SaleAlreadyReversedError,
    list_reversals,
    replace_sale,
    void_sale,
)
from core.shift_engine import close_shift, open_shift
from ui.billing_tab import BillingTab, CancelSaleDialog
from ui.security_dialog import SecurityDialog


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture()
def p55_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "brew_p55_data"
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


def test_1_four_case_stock_rollback_and_double_void_prevention(p55_ctx) -> None:
    """Scenario 1: All 4 physical rollback cases (sealed, peg rollover, tagged re-open, wastage) + double-void guard."""
    conn, admin, cashier, _db_file, _tmp_path = p55_ctx

    # Setup SKU A (750 ml, 10 sealed bottles)
    sku_a = add_sku(conn, admin, brand_name="Royal Stag Whisky", size_ml=750, category="Whisky")
    add_stock(conn, admin, sku_a, cases=0, loose_bottles=10)
    set_price(conn, admin, sku_a, pour_ml=750, selling_price=1100.0)
    set_price(conn, admin, sku_a, pour_ml=180, selling_price=240.0)

    # Case 1: Full sealed bottle sale (10 -> 9 sealed) -> void restores to 10 sealed, open_ml untouched
    s_sealed = record_sale(conn, cashier, sku_a, pour_ml=750, quantity=1, payment_mode="cash")
    assert get_sku(conn, sku_a)["sealed_bottles"] == 9
    v1 = void_sale(conn, cashier, s_sealed["sale_id"], reason="Mis-scan", restock=True)
    assert v1["status"] == "voided"
    assert v1["restocked"] is True
    assert get_sku(conn, sku_a)["sealed_bottles"] == 10
    assert get_sku(conn, sku_a)["open_ml"] == 0

    # Double-void MUST raise SaleAlreadyReversedError
    with pytest.raises(SaleAlreadyReversedError):
        void_sale(conn, admin, s_sealed["sale_id"], reason="Mis-scan", restock=True)

    # Case 2: Untagged peg sale (180 ml from 10 sealed -> 9 sealed + 570 ml open) -> void rolls back to 10 sealed + 0 ml open
    s_peg = record_sale(conn, cashier, sku_a, pour_ml=180, quantity=1, payment_mode="upi")
    assert get_sku(conn, sku_a)["sealed_bottles"] == 9
    assert get_sku(conn, sku_a)["open_ml"] == 570
    void_sale(conn, cashier, s_peg["sale_id"], reason="Wrong ML", restock=True)
    assert get_sku(conn, sku_a)["sealed_bottles"] == 10
    assert get_sku(conn, sku_a)["open_ml"] == 0

    # Case 3: Tagged bottle sale emptying BTL-0001 to 0 ml ('empty') -> void restores remaining_ml & flips status back to 'open'
    tag = open_tagged_bottle(conn, cashier, sku_a)
    assert tag["tag_code"] == "BTL-0001"
    set_price(conn, admin, sku_a, pour_ml=750, selling_price=1100.0)
    s_tag = record_sale(
        conn, cashier, sku_a, pour_ml=750, quantity=1, payment_mode="cash", tag_code="BTL-0001"
    )
    tag_empty = conn.execute(
        "SELECT remaining_ml, status, closed_at FROM open_bottle_tags WHERE tag_code = 'BTL-0001';"
    ).fetchone()
    assert tag_empty["remaining_ml"] == 0 and tag_empty["status"] == "empty" and tag_empty["closed_at"] is not None

    void_sale(conn, cashier, s_tag["sale_id"], reason="Mis-scan", restock=True)
    tag_reopened = conn.execute(
        "SELECT remaining_ml, status, closed_at FROM open_bottle_tags WHERE tag_code = 'BTL-0001';"
    ).fetchone()
    assert tag_reopened["remaining_ml"] == 750
    assert tag_reopened["status"] == "open"
    assert tag_reopened["closed_at"] is None

    # Case 4: Non-restock wastage void (restock=False) reverses ledger WITHOUT restoring stock & logs 'wastage_void'
    s_waste = record_sale(conn, cashier, sku_a, pour_ml=180, quantity=1, payment_mode="cash")
    sealed_before = get_sku(conn, sku_a)["sealed_bottles"]
    open_before = get_sku(conn, sku_a)["open_ml"]
    v_waste = void_sale(conn, cashier, s_waste["sale_id"], reason="Damaged / Spoiled", restock=False)
    assert v_waste["restocked"] is False
    assert get_sku(conn, sku_a)["sealed_bottles"] == sealed_before
    assert get_sku(conn, sku_a)["open_ml"] == open_before

    audit_row = conn.execute(
        "SELECT action_type FROM stock_audit_log WHERE sku_id = ? ORDER BY id DESC LIMIT 1;",
        (sku_a,),
    ).fetchone()
    assert audit_row["action_type"] == "wastage_void"

    ledger_debit = conn.execute(
        "SELECT entry_type, category, amount FROM ledger_entries WHERE reference_id = ?;",
        (f"SALE-{s_waste['sale_id']}",),
    ).fetchone()
    assert ledger_debit is not None
    assert ledger_debit["entry_type"] == "debit"
    assert ledger_debit["category"] == "sale_void_reversal"
    assert ledger_debit["amount"] == 240.0


def test_2_atomic_replacement_deltas_and_rollback_on_failure(p55_ctx) -> None:
    """Scenario 2: Collect extra (+₹70), refund difference (-₹70), and full rollback on out-of-stock replacement."""
    conn, admin, cashier, _db_file, _tmp_path = p55_ctx

    rs_id = add_sku(conn, admin, brand_name="Royal Stag", size_ml=750, category="Whisky")
    bp_id = add_sku(conn, admin, brand_name="Blenders Pride", size_ml=750, category="Whisky")
    empty_id = add_sku(conn, admin, brand_name="Out Of Stock Malt", size_ml=750, category="Whisky")

    add_stock(conn, admin, rs_id, cases=0, loose_bottles=5)
    add_stock(conn, admin, bp_id, cases=0, loose_bottles=5)
    # empty_id intentionally has 0 stock!

    set_price(conn, admin, rs_id, pour_ml=180, selling_price=180.0)
    set_price(conn, admin, bp_id, pour_ml=180, selling_price=250.0)
    set_price(conn, admin, empty_id, pour_ml=180, selling_price=500.0)

    # 1. Sell Royal Stag 180ml (₹180), then replace with Blenders Pride 180ml (₹250) -> +₹70 collect_extra
    orig = record_sale(conn, cashier, rs_id, pour_ml=180, quantity=1, payment_mode="cash")
    rep = replace_sale(
        conn,
        cashier,
        original_sale_id=orig["sale_id"],
        new_sku_id=bp_id,
        new_pour_ml=180,
        new_quantity=1,
        reason="Customer Changed Mind",
        restock_original=True,
    )
    assert rep["price_delta"] == 70.0
    assert rep["settlement_action"] == "collect_extra"
    assert rep["settlement_message"] == "Collect ₹70.00 extra from customer"

    # Royal Stag restored to 5 sealed + 0 ml open; Blenders Pride deducted to 4 sealed + 570 ml open
    assert get_sku(conn, rs_id)["sealed_bottles"] == 5 and get_sku(conn, rs_id)["open_ml"] == 0
    assert get_sku(conn, bp_id)["sealed_bottles"] == 4 and get_sku(conn, bp_id)["open_ml"] == 570

    orig_row = conn.execute("SELECT status, replaced_by_sale_id FROM sales WHERE id = ?;", (orig["sale_id"],)).fetchone()
    assert orig_row["status"] == "replaced"
    assert orig_row["replaced_by_sale_id"] == rep["new_sale_id"]

    # 2. Reverse delta: replace Blenders Pride (₹250) back with Royal Stag (₹180) -> -₹70 refund_difference
    rep_down = replace_sale(
        conn,
        cashier,
        original_sale_id=rep["new_sale_id"],
        new_sku_id=rs_id,
        new_pour_ml=180,
        new_quantity=1,
        reason="Customer Changed Mind",
        restock_original=True,
    )
    assert rep_down["price_delta"] == -70.0
    assert rep_down["settlement_action"] == "refund_difference"
    assert rep_down["settlement_message"] == "Refund ₹70.00 to customer"

    # 3. Failure rollback: attempting to replace active sale with out-of-stock SKU rolls back EVERYTHING
    active_sale_id = rep_down["new_sale_id"]
    rs_before = get_sku(conn, rs_id)
    ledger_count_before = conn.execute("SELECT COUNT(*) FROM ledger_entries;").fetchone()[0]

    with pytest.raises(InsufficientStockError):
        replace_sale(
            conn,
            cashier,
            original_sale_id=active_sale_id,
            new_sku_id=empty_id,
            new_pour_ml=180,
            new_quantity=1,
        )

    still_active = conn.execute(
        "SELECT status, replaced_by_sale_id FROM sales WHERE id = ?;", (active_sale_id,)
    ).fetchone()
    assert still_active["status"] == "active"
    assert still_active["replaced_by_sale_id"] is None
    assert get_sku(conn, rs_id)["sealed_bottles"] == rs_before["sealed_bottles"]
    assert get_sku(conn, rs_id)["open_ml"] == rs_before["open_ml"]
    assert conn.execute("SELECT COUNT(*) FROM ledger_entries;").fetchone()[0] == ledger_count_before


def test_3_antitheft_grace_window_and_admin_override(p55_ctx) -> None:
    """Scenario 3: 5-min grace window for own sale, block >5min or other cashier without override, succeed with Admin override."""
    conn, admin, cashier1, _db_file, _tmp_path = p55_ctx

    create_user(conn, admin, "cashier2", "c2pass!", "cashier")
    cashier2 = authenticate(conn, "cashier2", "c2pass!")
    assert cashier2 is not None

    sku_id = add_sku(conn, admin, brand_name="Old Monk Rum", size_ml=750, category="Rum")
    add_stock(conn, admin, sku_id, cases=1, loose_bottles=0)
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=200.0)

    # 1. Cashier1 voids own recent sale within grace window -> succeeds
    s_recent = record_sale(conn, cashier1, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    v_ok = void_sale(conn, cashier1, s_recent["sale_id"], reason="Mis-scan", grace_window_sec=300)
    assert v_ok["authorized_by"] == cashier1.user_id

    # 2. Cashier1 tries to void own sale backdated 10 minutes ago without override -> blocked!
    s_old = record_sale(conn, cashier1, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    ten_mins_ago = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with atomic_transaction(conn):
        conn.execute("UPDATE sales SET sold_at = ? WHERE id = ?;", (ten_mins_ago, s_old["sale_id"]))

    with pytest.raises(AdminOverrideRequiredError):
        void_sale(conn, cashier1, s_old["sale_id"], reason="Customer Changed Mind", grace_window_sec=300)

    # Verify zero DB mutation after blocked attempt
    assert conn.execute("SELECT status FROM sales WHERE id = ?;", (s_old["sale_id"],)).fetchone()["status"] == "active"

    # 3. Cashier2 tries to void Cashier1's recent sale without override -> blocked!
    s_c1 = record_sale(conn, cashier1, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    with pytest.raises(AdminOverrideRequiredError):
        void_sale(conn, cashier2, s_c1["sale_id"], reason="Mis-scan", grace_window_sec=300)

    # Wrong override password also rejected
    with pytest.raises(AdminOverrideRequiredError):
        void_sale(
            conn,
            cashier1,
            s_old["sale_id"],
            reason="Customer Changed Mind",
            admin_override=(DEFAULT_ADMIN_USERNAME, "wrong-pw"),
        )

    # 4. Valid Admin override succeeds and logs Admin as reversed_by
    v_override = void_sale(
        conn,
        cashier1,
        s_old["sale_id"],
        reason="Customer Changed Mind",
        admin_override=(DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD),
    )
    assert v_override["authorized_by"] == admin.user_id
    row = conn.execute("SELECT status, reversed_by FROM sales WHERE id = ?;", (s_old["sale_id"],)).fetchone()
    assert row["status"] == "voided"
    assert row["reversed_by"] == admin.user_id


def test_4_shift_handover_views_monthly_summary_pdf_excel_and_migration(p55_ctx) -> None:
    """Scenario 4: Views, close_shift() cross-shift refund math, monthly summary, PDF/Excel audits & idempotent migration."""
    conn, admin, cashier, _db_file, tmp_path = p55_ctx
    now = datetime.now(timezone.utc)
    year, month = now.year, now.month

    sku_id = add_sku(conn, admin, brand_name="Jameson Irish", size_ml=750, category="Whisky")
    add_stock(conn, admin, sku_id, cases=2, loose_bottles=0)
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=600.0)
    set_price(conn, admin, sku_id, pour_ml=750, selling_price=2400.0)

    # Prior-shift cash sale (backdated 1 hour earlier) -> will be refunded during the new shift!
    s_prior = record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    one_hr_ago = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with atomic_transaction(conn):
        conn.execute("UPDATE sales SET sold_at = ? WHERE id = ?;", (one_hr_ago, s_prior["sale_id"]))

    # Open cashier shift with ₹2,000 float
    open_shift(conn, cashier, opening_cash=2000.0)

    # During shift:
    # - Active cash sale: ₹2,400
    # - Cash sale ₹600 that gets voided (restock=False wastage) -> should NOT count in active cash sales
    # - Cross-shift refund of s_prior (₹600 cash) with Admin override -> subtracts ₹600 from physical cash drawer!
    record_sale(conn, cashier, sku_id, pour_ml=750, quantity=1, payment_mode="cash")
    s_void_in_shift = record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    void_sale(conn, cashier, s_void_in_shift["sale_id"], reason="Damaged / Spoiled", restock=False)
    void_sale(
        conn,
        cashier,
        s_prior["sale_id"],
        reason="Customer Changed Mind",
        restock=True,
        admin_override=(DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD),
    )

    # Expected drawer cash = 2000 (float) + 2400 (active cash) - 600 (cross-shift cash refund) = ₹3,800
    shift_summary = close_shift(conn, cashier, actual_cash=3800.0, notes="Balanced handover")
    assert shift_summary["cash_sales"] == 2400.0
    assert shift_summary["cross_shift_cash_refunds"] == 600.0
    assert shift_summary["expected_cash"] == 3800.0
    assert shift_summary["cash_variance"] == 0.0
    assert shift_summary["void_count"] == 2
    assert shift_summary["wastage_count"] == 1

    # Analytics views exclude voided sales (only the ₹2,400 active sale remains)
    brand_row = conn.execute("SELECT total_revenue FROM v_monthly_brand_sales WHERE sku_id = ?;", (sku_id,)).fetchone()
    assert brand_row["total_revenue"] == 2400.0

    # Monthly summary reflects exact active sales + reversals_summary
    summary = get_monthly_summary(conn, year, month)
    assert summary["sales_by_mode"]["total_sales"] == 2400.0
    assert summary["reversals_summary"]["void_count"] == 2
    assert summary["reversals_summary"]["void_amount"] == 1200.0
    assert summary["reversals_summary"]["wastage_count"] == 1

    # Monthly PDF & Excel include the Voids/Replacements audit
    pdf_path = generate_monthly_pdf(conn, year, month)
    xlsx_path = generate_monthly_excel(conn, year, month)

    with pdfplumber.open(str(pdf_path)) as pdf:
        pdf_text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    assert "Voids, Replacements & Wastage Audit" in pdf_text
    assert "Damaged / Spoiled" in pdf_text
    assert "Wastage" in pdf_text

    wb = openpyxl.load_workbook(str(xlsx_path))
    try:
        assert "Voids_Replacements" in wb.sheetnames
        rev_rows = list(wb["Voids_Replacements"].iter_rows(min_row=2, values_only=True))
        assert len(rev_rows) == 2
    finally:
        wb.close()

    # Verify idempotent migration upgrades a legacy pre-Phase-5.5 SQLite database safely
    legacy_db = tmp_path / "legacy_pre55.db"
    with closing(sqlite3.connect(str(legacy_db))) as lconn:
        lconn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, role TEXT, is_active INTEGER DEFAULT 1, created_at TEXT);
            CREATE TABLE skus (id INTEGER PRIMARY KEY, ksbcl_code TEXT, barcode TEXT, category TEXT, brand_name TEXT, size_ml INTEGER, bottles_per_case INTEGER, empty_weight_g REAL, full_weight_g REAL, sealed_bottles INTEGER DEFAULT 0, open_ml INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1, created_at TEXT);
            CREATE TABLE open_bottle_tags (id INTEGER PRIMARY KEY, tag_code TEXT UNIQUE, sku_id INTEGER, remaining_ml INTEGER, opened_at TEXT, closed_at TEXT, status TEXT DEFAULT 'open');
            CREATE TABLE sales (id INTEGER PRIMARY KEY, bill_no TEXT, sold_at TEXT, sku_id INTEGER, tag_code TEXT, pour_ml INTEGER, quantity INTEGER, unit_price REAL, total_amount REAL, payment_mode TEXT, customer_name TEXT, cashier_id INTEGER);
            INSERT INTO users (id, username, password_hash, role) VALUES (1, 'admin', 'h', 'admin');
            INSERT INTO skus (id, category, brand_name, size_ml, bottles_per_case) VALUES (1, 'Whisky', 'Legacy', 750, 12);
            INSERT INTO sales (id, sold_at, sku_id, pour_ml, quantity, unit_price, total_amount, payment_mode, cashier_id) VALUES (1, '2026-11-01T10:00:00Z', 1, 180, 1, 200, 200, 'cash', 1);
            """
        )
    init_db(legacy_db)
    with closing(get_connection(legacy_db)) as uconn:
        cols = {r["name"] for r in uconn.execute("PRAGMA table_info(sales);").fetchall()}
        assert {"status", "void_reason", "restocked", "reversed_by", "reversed_at", "replaced_by_sale_id"}.issubset(cols)
        migrated_sale = uconn.execute("SELECT status, restocked FROM sales WHERE id = 1;").fetchone()
        assert migrated_sale["status"] == "active" and migrated_sale["restocked"] == 0


def test_5_headless_ui_clear_lane_cancel_replace_and_security_audit(qapp, p55_ctx) -> None:
    """Scenario 5: Lane Clear buttons, CancelSaleDialog auto-uncheck, BillingTab Void/Replace, SecurityDialog 3rd tab."""
    conn, admin, cashier, _db_file, _tmp_path = p55_ctx

    rs_id = add_sku(conn, admin, brand_name="Royal Stag", size_ml=750, category="Whisky", barcode="8901112223334")
    bp_id = add_sku(conn, admin, brand_name="Blenders Pride", size_ml=750, category="Whisky", barcode="8904445556667")
    add_stock(conn, admin, rs_id, cases=1, loose_bottles=0)
    add_stock(conn, admin, bp_id, cases=1, loose_bottles=0)
    set_price(conn, admin, rs_id, pour_ml=180, selling_price=180.0)
    set_price(conn, admin, bp_id, pour_ml=180, selling_price=250.0)

    tab = BillingTab(conn, cashier, enforce_shift_lock=False)
    try:
        # 1. Lane 1 & Lane 2 Clear Lane clears pre-bill mis-scans with zero DB writes
        sales_before = conn.execute("SELECT COUNT(*) FROM sales;").fetchone()[0]
        tab.handle_lane_scan(1, "8901112223334")
        tab.handle_lane_scan(2, "8904445556667")
        assert tab.lane_scans[1] is not None and tab.lane_scans[2] is not None

        tab.lane1_clear_btn.click()
        tab.lane2_clear_btn.click()
        assert tab.lane_scans[1] is None and tab.lane_scans[2] is None
        assert "Ready for USB-COM scan" in tab.lane1_label.text()
        assert "Ready for USB-COM scan" in tab.lane2_label.text()
        assert conn.execute("SELECT COUNT(*) FROM sales;").fetchone()[0] == sales_before

        # 2. Record two sales via BillingTab
        s1 = record_sale(conn, cashier, rs_id, pour_ml=180, quantity=1, payment_mode="cash")
        s2 = record_sale(conn, cashier, rs_id, pour_ml=180, quantity=1, payment_mode="cash")
        tab.refresh_data()
        assert tab.recent_sales_table.columnCount() == 8
        assert tab.recent_sales_table.rowCount() == 2

        # 3. Verify CancelSaleDialog auto-unchecks restock on "Damaged / Spoiled"
        cancel_dlg = CancelSaleDialog(tab._recent_sales[0], parent=tab)
        assert cancel_dlg.restock_checkbox.isChecked() is True
        cancel_dlg.reason_combo.setCurrentText("Damaged / Spoiled")
        assert cancel_dlg.restock_checkbox.isChecked() is False
        cancel_dlg.close()

        # 4. Perform Void & Atomic Replace through BillingTab
        v_res = tab.perform_void_sale(s1["sale_id"], "Damaged / Spoiled", restock=False)
        assert v_res is not None and v_res["status"] == "voided"

        r_res = tab.perform_replace_sale(
            s2["sale_id"], bp_id, 180, 1, reason="Customer Changed Mind", restock_original=True
        )
        assert r_res is not None and r_res["price_delta"] == 70.0
        assert "Collect ₹70.00 extra from customer" in tab.settlement_banner.text()

        # Verify Recent Sales Status column shows ACTIVE, REPLACED, VOIDED
        statuses = {tab.recent_sales_table.item(r, 7).text() for r in range(tab.recent_sales_table.rowCount())}
        assert {"ACTIVE", "REPLACED", "VOIDED"}.issubset(statuses)
    finally:
        tab.close()

    # 5. SecurityDialog displays 3rd tab "Voids & Replacements Audit" with both reversals
    sec = SecurityDialog(conn, admin)
    try:
        assert sec.tabs.count() == 3
        assert sec.tabs.tabText(2) == "Voids & Replacements Audit"
        assert sec.reversals_table.rowCount() == 2
        assert len(list_reversals(conn, admin)) == 2
    finally:
        sec.close()
        qapp.processEvents()
