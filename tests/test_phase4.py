"""Comprehensive Phase 4 headless PyQt5 UI, integration, and static air-gap audit tests."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import time
import tokenize

# Must be set BEFORE importing/creating QApplication so tests run 100% headless
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt5.QtWidgets import QApplication
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    authenticate,
    ensure_default_users,
)
from core.db import get_connection, init_db
from core.inventory_engine import add_sku, add_stock, get_sku, record_sale, set_price
from core.ksbcl_parser import get_pending_shortages
from core.ledger_engine import add_consumable
from core.local_ai import LlamaServerManager, LocalAIUnavailableError
from core.paths import ENV_DATA_DIR, get_project_root
from ui.main_window import MainWindow


class _MockOfflineLLM(LlamaServerManager):
    """Test double that never spawns llama-server and records stop() calls."""

    def __init__(self) -> None:
        super().__init__()
        self.stop_called_count = 0

    def chat_completion(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.1,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> str:
        raise LocalAIUnavailableError("Offline test double (fallback mode)")

    def stop(self) -> None:
        self.stop_called_count += 1
        super().stop()


def _generate_ksbcl_pdf(pdf_path: Path, invoice_no: str = "KSBCL/2026/008801") -> Path:
    styles = getSampleStyleSheet()
    story = [
        Paragraph("<b>KARNATAKA STATE BEVERAGES CORPORATION LIMITED (KSBCL)</b>", styles["Title"]),
        Paragraph(
            f"Invoice No: {invoice_no} &nbsp;&nbsp; Invoice Date: 22-11-2026<br/>"
            "Permit No: TP-KA-998877",
            styles["Normal"],
        ),
        Spacer(1, 6),
    ]
    table_data = [
        ["Sl", "Item Description", "BPC", "CBs", "Btls", "Rate/Case", "Amount"],
        ["1", "Royal Stag Deluxe Whisky 750ML(0866)", "12", "10", "0", "6,240.00", "62,400.00"],
        ["2", "Kingfisher Strong Beer 650ML(1102)", "12", "5", "0", "1,950.00", "9,750.00"],
    ]
    tbl = Table(
        table_data,
        colWidths=[10 * mm, 76 * mm, 14 * mm, 16 * mm, 16 * mm, 26 * mm, 28 * mm],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 6))
    story.append(Paragraph("TCS @ 1%: Rs. 721.50<br/>Net Invoice Value: Rs. 72,871.50", styles["Normal"]))
    SimpleDocTemplate(str(pdf_path), pagesize=A4).build(story)
    return pdf_path


def _wait_until(predicate, timeout_sec: float = 5.0) -> None:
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
    assert predicate(), "Timed out waiting for Qt worker/UI state."


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture()
def ui_ctx(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "brew_ui_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    db_file = init_db()
    conn = get_connection(db_file)
    ensure_default_users(conn)
    llm = _MockOfflineLLM()
    win = MainWindow(conn=conn, db_path=db_file, llm_manager=llm)
    try:
        yield win, conn, db_file, llm, tmp_path
    finally:
        win.close()
        qapp.processEvents()
        conn.close()


def test_1_login_and_rbac_navigation(ui_ctx) -> None:
    """Scenario 1: Cashier hides Admin-only tabs/controls; Admin reveals all tabs."""
    win, _conn, _db_file, _llm, _tmp_path = ui_ctx

    # Wrong password shows inline error banner
    win.login_widget.username_input.setText(DEFAULT_CASHIER_USERNAME)
    win.login_widget.password_input.setText("wrong-password")
    assert win.login_widget.attempt_login() is None
    assert not win.login_widget.error_label.isHidden()

    # Login as Cashier
    win.login_widget.username_input.setText(DEFAULT_CASHIER_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_CASHIER_PASSWORD)
    cashier_session = win.login_widget.attempt_login()
    assert cashier_session is not None and cashier_session.role == "cashier"

    # Cashier MUST NOT see Analytics & AI or KSBCL Stock-In / price controls
    assert "analytics" not in win.nav_buttons
    assert win.analytics_tab is None
    assert win.inventory_tab is not None
    assert win.inventory_tab.sub_tabs.count() == 1
    assert win.inventory_tab.ksbcl_subtab is None
    assert win.inventory_tab.admin_toolbar.isHidden()
    assert win.ledger_tab is not None
    assert win.ledger_tab.ledger_panel.isHidden()
    assert win.ledger_tab.reports_panel.isHidden()

    # Logout and login as Admin -> all tabs & write controls visible
    win.logout()
    win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
    admin_session = win.login_widget.attempt_login()
    assert admin_session is not None and admin_session.role == "admin"

    assert set(win.nav_buttons.keys()) == {"billing", "inventory", "ledger", "analytics"}
    assert win.analytics_tab is not None
    assert win.inventory_tab is not None
    assert win.inventory_tab.sub_tabs.count() == 3
    assert win.inventory_tab.ksbcl_subtab is not None
    assert not win.inventory_tab.admin_toolbar.isHidden()
    assert win.ledger_tab is not None
    assert not win.ledger_tab.ledger_panel.isHidden()
    assert not win.ledger_tab.reports_panel.isHidden()


def test_2_barcode_scan_and_partial_peg_billing(ui_ctx) -> None:
    """Scenario 2: Scan barcode 8901234567890 -> select 180ml -> Record Sale -> -1 sealed, 570ml open."""
    win, conn, _db_file, _llm, _tmp_path = ui_ctx
    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None

    sku_id = add_sku(
        conn,
        admin,
        brand_name="McDowell's No.1 Whisky",
        size_ml=750,
        category="Whisky",
        barcode="8901234567890",
    )
    add_stock(conn, admin, sku_id, cases=1, loose_bottles=0)  # 12 sealed
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=260.0)

    # Login as Cashier to perform counter sale
    win.login_widget.username_input.setText(DEFAULT_CASHIER_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_CASHIER_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.billing_tab is not None

    # Simulate USB keyboard-wedge barcode scan
    win.billing_tab.scanner_input.setText("8901234567890")
    win.billing_tab.handle_scanner_input()
    assert win.billing_tab._selected_sku is not None
    assert win.billing_tab._selected_sku["id"] == sku_id

    # Select 180 ml pour and click Record Sale
    assert win.billing_tab.select_pour_ml(180) is True
    win.billing_tab.record_sale_btn.click()

    updated_sku = get_sku(conn, sku_id)
    assert updated_sku["sealed_bottles"] == 11
    assert updated_sku["open_ml"] == 570


def test_3_ksbcl_staged_pdf_nl_shortage_patch_and_commit(ui_ctx) -> None:
    """Scenario 3: Stage KSBCL PDF -> NL shortage note via QThread -> Commit -> verify stock & pending shortage."""
    win, conn, _db_file, _llm, tmp_path = ui_ctx
    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None

    rs_id = add_sku(
        conn,
        admin,
        brand_name="Royal Stag Deluxe Whisky",
        size_ml=750,
        category="Whisky",
        ksbcl_code="0866",
    )
    add_stock(conn, admin, rs_id, cases=2, loose_bottles=0)  # 24 sealed bottles

    # Login as Admin
    win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.inventory_tab is not None

    # Stage generated KSBCL PDF (Royal Stag 10c + Kingfisher 5c)
    pdf_path = _generate_ksbcl_pdf(tmp_path / "ksbcl_ui_stage.pdf")
    staged = win.inventory_tab.load_ksbcl_pdf(pdf_path)
    assert staged is not None
    assert win.inventory_tab.staging_table.rowCount() == 2

    # Apply NL shortage note via background QThread
    completed_results: list[dict] = []
    win.inventory_tab.shortage_parse_completed.connect(completed_results.append)
    win.inventory_tab.shortage_note_input.setText("1 case of Royal Stag 750ml didn't come")
    win.inventory_tab.apply_shortage_note_async()
    _wait_until(lambda: len(completed_results) == 1)

    assert win.inventory_tab.staging_table.item(0, 6).text() == "12"
    assert win.inventory_tab.staging_table.item(0, 7).text() == "pending_delivery"

    # Commit staged invoice via button click
    win.inventory_tab.commit_invoice_btn.click()

    # Existing 24 + received 9*12 (108) = 132 sealed bottles (11 cases, 0 loose)
    rs_after = get_sku(conn, rs_id)
    assert rs_after["sealed_bottles"] == 132

    # Shortage of 12 bottles appears in Pending Shortages
    pending = get_pending_shortages(conn)
    assert len(pending) == 1
    assert pending[0]["shortage_bottles"] == 12
    assert win.inventory_tab.shortages_table.rowCount() == 1


def test_4_ledger_exports_charts_ai_fallback_and_clean_shutdown(ui_ctx) -> None:
    """Scenario 4: PDF/Excel exports, Matplotlib charts, AI fallback QThread, and closeEvent stop()."""
    win, conn, _db_file, llm, _tmp_path = ui_ctx
    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None

    sku_id = add_sku(conn, admin, brand_name="Blenders Pride", size_ml=750, category="Whisky")
    add_stock(conn, admin, sku_id, cases=2, loose_bottles=0)
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=320.0)
    record_sale(conn, admin, sku_id, pour_ml=180, quantity=2, payment_mode="upi")
    add_consumable(conn, admin, name="Mineral Water 1L", unit="bottles", initial_qty=40, unit_price=20.0)

    win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.ledger_tab is not None
    assert win.analytics_tab is not None

    # Generate Monthly PDF & Excel reports
    pdf_out = win.ledger_tab.export_monthly_pdf()
    xlsx_out = win.ledger_tab.export_monthly_excel()
    assert pdf_out is not None and pdf_out.exists() and pdf_out.stat().st_size > 1000
    assert xlsx_out is not None and xlsx_out.exists() and xlsx_out.stat().st_size > 1000

    # Refresh Matplotlib charts cleanly
    win.analytics_tab.refresh_charts()

    # Run AI Copilot query via QThread -> offline fallback returns Blenders Pride
    ai_results: list[dict] = []
    win.analytics_tab.query_completed.connect(ai_results.append)
    win.analytics_tab.ask_question("which brand has the highest sales?")
    _wait_until(lambda: len(ai_results) == 1)

    assert ai_results[0]["mode"] == "fallback"
    assert "Blenders Pride" in ai_results[0]["answer"]
    assert "Blenders Pride" in win.analytics_tab.chat_display.toPlainText()

    # closeEvent MUST call llm_manager.stop() cleanly
    stops_before = llm.stop_called_count
    win.close()
    assert llm.stop_called_count == stops_before + 1


def test_5_static_privacy_airgap_audit_and_linux_deploy_script() -> None:
    """Scenario 5: Zero forbidden network/tunnel strings or imports across core/, ui/, main.py + valid LF deploy script."""
    root = get_project_root()
    py_files = [
        *sorted((root / "core").glob("*.py")),
        *sorted((root / "ui").glob("*.py")),
        root / "main.py",
    ]
    assert len(py_files) >= 15

    forbidden_imports = {"flask", "fastapi", "requests"}
    forbidden_tokens = ("0.0.0.0", "cloudflare", "ngrok", "import flask", "import fastapi", "import requests")

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))

        # 1. AST import check (zero forbidden imports anywhere)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0].lower()
                    assert top not in forbidden_imports, f"Forbidden import {alias.name!r} in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0].lower()
                assert top not in forbidden_imports, f"Forbidden import from {node.module!r} in {py_file}"

        # 2. Check all non-docstring runtime string literals in AST
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstring_nodes.add(id(node.body[0].value))

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
                lower_val = node.value.lower()
                for bad in forbidden_tokens:
                    assert bad not in lower_val, f"Forbidden runtime literal {bad!r} in {py_file}"

        # 3. For all Phase 4 UI files and main.py, assert zero occurrences even in raw text/comments
        if py_file.parent.name == "ui" or py_file.name == "main.py":
            lower_src = source.lower()
            for bad in forbidden_tokens:
                assert bad not in lower_src, f"Forbidden pattern {bad!r} found in {py_file}"

        # 4. Verify non-comment code lines across every file contain no forbidden patterns
        with py_file.open("rb") as fh:
            for tok in tokenize.tokenize(fh.readline):
                if tok.type in (tokenize.COMMENT, tokenize.STRING, tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE):
                    continue
                lower_tok = tok.string.lower()
                for bad in ("cloudflare", "ngrok", "flask", "fastapi"):
                    assert bad not in lower_tok, f"Forbidden code token {tok.string!r} in {py_file}"

    # Verify Linux Mint deployment kit exists with strict LF line endings
    setup_sh = root / "linux_deploy" / "setup_linux_mint.sh"
    readme_md = root / "linux_deploy" / "README_DEPLOY.md"
    assert setup_sh.is_file()
    assert readme_md.is_file()

    raw_sh = setup_sh.read_bytes()
    assert b"\r\n" not in raw_sh, "setup_linux_mint.sh must use LF (Unix) line endings only!"
    sh_text = raw_sh.decode("utf-8")
    assert sh_text.startswith("#!/usr/bin/env bash\n")
    assert "zram-tools" in sh_text
    assert "PERCENT=100" in sh_text
    assert "ALGO=lz4" in sh_text
    assert "55 23 * * *" in sh_text
    assert "0.0.0.0" not in sh_text
    assert "ngrok" not in sh_text.lower()
    assert "cloudflare" not in sh_text.lower()
