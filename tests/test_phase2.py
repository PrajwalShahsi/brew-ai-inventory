"""Comprehensive Phase 2 test suite for BREW v2 (KSBCL parser, ledger, consumables, PDF/Excel reports)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pdfplumber
import pytest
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
    PermissionDeniedError,
    authenticate,
    ensure_default_users,
)
from core.db import get_connection, init_db
from core.inventory_engine import (
    add_sku,
    add_stock,
    get_sku,
    record_sale,
    set_price,
)
from core.ksbcl_parser import (
    DuplicateInvoiceError,
    InvoiceStateError,
    apply_shortage_patches,
    commit_staged_invoice,
    get_pending_shortages,
    get_staged_invoice_details,
    normalize_ksbcl_item_name,
    parse_ksbcl_pdf,
    resolve_shortage,
    stage_ksbcl_invoice,
)
from core.ledger_engine import (
    add_consumable,
    add_ledger_entry,
    adjust_consumable,
    get_monthly_summary,
)
from core.paths import ENV_DATA_DIR, get_exports_dir
from core.pdf_reports import generate_monthly_excel, generate_monthly_pdf


def _generate_ksbcl_invoice_pdf(
    pdf_path: Path,
    *,
    invoice_no: str = "KSBCL/2026/004512",
    permit_no: str = "TP-KA-889102",
    invoice_date: str = "15-11-2026",
    tcs_amount: float = 1485.50,
    total_amount: float = 150035.50,
    rows: list[list[str]] | None = None,
    borderless: bool = False,
) -> Path:
    """Create a realistic Karnataka KSBCL Bill of Invoice PDF using ReportLab."""
    styles = getSampleStyleSheet()
    story = [
        Paragraph("<b>KARNATAKA STATE BEVERAGES CORPORATION LIMITED (KSBCL)</b>", styles["Title"]),
        Paragraph("<b>BILL OF INVOICE — IMFL / BEER SUPPLY</b>", styles["Heading3"]),
        Spacer(1, 4),
        Paragraph(
            f"Invoice No: {invoice_no} &nbsp;&nbsp;&nbsp; Invoice Date: {invoice_date}<br/>"
            f"Permit No: {permit_no} &nbsp;&nbsp;&nbsp; Depot: Bengaluru Central Depot<br/>"
            f"Licensee: Yashaswi Bar &amp; Restaurant",
            styles["Normal"],
        ),
        Spacer(1, 8),
    ]

    item_rows = rows or [
        ["1", "Royal Stag Deluxe Whisky 750ML(0866)", "12", "20", "8", "6,240.00", "128,960.00"],
        ["2", "Kingfisher Strong Beer 650ML(1102)", "12", "10", "0", "1,959.00", "19,590.00"],
    ]

    if borderless:
        story.append(Paragraph("Sl Item Description CBs Btls Rate Amount", styles["Normal"]))
        for r in item_rows:
            story.append(
                Paragraph(f"{r[0]} {r[1]} {r[3]} {r[4]} {r[5]} {r[6]}", styles["Normal"])
            )
    else:
        table_data = [
            ["Sl", "Item Description", "BPC", "CBs", "Btls", "Rate/Case", "Amount"],
            *item_rows,
            ["", "Total", "", "30", "8", "", "148,550.00"],
        ]
        tbl = Table(
            table_data,
            colWidths=[10 * mm, 76 * mm, 14 * mm, 16 * mm, 16 * mm, 26 * mm, 28 * mm],
        )
        tbl.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(tbl)

    story.append(Spacer(1, 8))
    story.append(
        Paragraph(
            f"TCS @ 1%: Rs. {tcs_amount:,.2f}<br/>"
            f"<b>Net Invoice Value: Rs. {total_amount:,.2f}</b>",
            styles["Normal"],
        )
    )

    doc = SimpleDocTemplate(str(pdf_path), pagesize=A4)
    doc.build(story)
    return pdf_path


@pytest.fixture()
def phase2_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Set up an isolated BREW_DATA_DIR, fresh SQLite DB, and default admin + cashier sessions."""
    data_root = tmp_path / "brew_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    db_file = init_db()
    conn = get_connection(db_file)
    try:
        ensure_default_users(conn)
        admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
        cashier = authenticate(conn, DEFAULT_CASHIER_USERNAME, DEFAULT_CASHIER_PASSWORD)
        assert admin is not None and cashier is not None
        yield conn, admin, cashier, tmp_path
    finally:
        conn.close()


def test_1_parse_ksbcl_pdf_tabular_and_fallback(phase2_ctx) -> None:
    """Scenario 1: Parse generated KSBCL Bill of Invoice PDF (headers + rows + normalization)."""
    _conn, _admin, _cashier, tmp_path = phase2_ctx

    norm = normalize_ksbcl_item_name("Royal Stag Deluxe Whisky 750ML(0866)")
    assert norm == {
        "brand_name": "Royal Stag Deluxe Whisky",
        "size_ml": 750,
        "ksbcl_code": "0866",
    }

    pdf_path = _generate_ksbcl_invoice_pdf(tmp_path / "ksbcl_inv_001.pdf")
    parsed = parse_ksbcl_pdf(pdf_path)

    assert parsed["invoice_no"] == "KSBCL/2026/004512"
    assert parsed["invoice_date"] == "2026-11-15"
    assert parsed["permit_no"] == "TP-KA-889102"
    assert parsed["tcs_amount"] == 1485.50
    assert parsed["total_amount"] == 150035.50
    assert len(parsed["items"]) == 2

    item0 = parsed["items"][0]
    assert item0["raw_item_name"] == "Royal Stag Deluxe Whisky 750ML(0866)"
    assert item0["brand_name"] == "Royal Stag Deluxe Whisky"
    assert item0["ksbcl_code"] == "0866"
    assert item0["size_ml"] == 750
    assert item0["bottles_per_case"] == 12
    assert item0["billed_cases"] == 20
    assert item0["billed_loose_bottles"] == 8
    assert item0["rate_per_case"] == 6240.0
    assert item0["line_total"] == 128960.0

    item1 = parsed["items"][1]
    assert item1["brand_name"] == "Kingfisher Strong Beer"
    assert item1["ksbcl_code"] == "1102"
    assert item1["size_ml"] == 650
    assert item1["bottles_per_case"] == 12
    assert item1["billed_cases"] == 10
    assert item1["billed_loose_bottles"] == 0
    assert item1["line_total"] == 19590.0

    # Also verify line-by-line regex fallback when table borders are absent
    borderless_pdf = _generate_ksbcl_invoice_pdf(
        tmp_path / "ksbcl_borderless.pdf",
        invoice_no="KSBCL/2026/004599",
        borderless=True,
    )
    parsed_fallback = parse_ksbcl_pdf(borderless_pdf)
    assert parsed_fallback["invoice_no"] == "KSBCL/2026/004599"
    assert len(parsed_fallback["items"]) == 2
    assert parsed_fallback["items"][0]["billed_cases"] == 20
    assert parsed_fallback["items"][0]["billed_loose_bottles"] == 8


def test_2_duplicate_invoice_rejected_and_rbac_enforced(phase2_ctx) -> None:
    """Scenario 2: Duplicate invoice_no raises DuplicateInvoiceError; cashier blocked."""
    conn, admin, cashier, tmp_path = phase2_ctx

    pdf_path = _generate_ksbcl_invoice_pdf(tmp_path / "ksbcl_dup.pdf")

    with pytest.raises(PermissionDeniedError):
        stage_ksbcl_invoice(conn, cashier, pdf_path)

    staged = stage_ksbcl_invoice(conn, admin, pdf_path)
    assert staged["status"] == "staged"
    assert staged["invoice_no"] == "KSBCL/2026/004512"

    count_before = conn.execute("SELECT COUNT(*) FROM ksbcl_invoices;").fetchone()[0]
    items_before = conn.execute("SELECT COUNT(*) FROM ksbcl_invoice_items;").fetchone()[0]

    with pytest.raises(DuplicateInvoiceError):
        stage_ksbcl_invoice(conn, admin, pdf_path)

    assert conn.execute("SELECT COUNT(*) FROM ksbcl_invoices;").fetchone()[0] == count_before
    assert conn.execute("SELECT COUNT(*) FROM ksbcl_invoice_items;").fetchone()[0] == items_before


def test_3_and_4_staged_shortage_commit_and_later_resolution(phase2_ctx) -> None:
    """Scenarios 3 & 4: Stage -> shortage patch -> verify untouched -> commit (44c+3b=531) -> resolve (45c+3b=543)."""
    conn, admin, cashier, tmp_path = phase2_ctx

    # Seed Royal Stag Deluxe Whisky 750ml with 24 cases + 7 loose (295 sealed) + 570 ml open
    rs_sku_id = add_sku(
        conn,
        admin,
        brand_name="Royal Stag Deluxe Whisky",
        size_ml=750,
        category="Whisky",
        ksbcl_code="0866",
    )
    add_stock(conn, admin, rs_sku_id, cases=24, loose_bottles=8, note="Opening stock")
    set_price(conn, admin, rs_sku_id, pour_ml=180, selling_price=240.0)
    record_sale(conn, cashier, rs_sku_id, pour_ml=180, quantity=1, payment_mode="cash")

    rs_before = get_sku(conn, rs_sku_id)
    assert rs_before["sealed_bottles"] == 295
    assert rs_before["open_ml"] == 570

    # Stage KSBCL invoice (Royal Stag 20c + 8b, Kingfisher Strong 10c + 0b)
    pdf_path = _generate_ksbcl_invoice_pdf(tmp_path / "ksbcl_delivery.pdf")
    staged = stage_ksbcl_invoice(conn, admin, pdf_path)
    invoice_id = staged["id"]

    # Auto-matched Royal Stag by ksbcl_code; Kingfisher is unmatched (sku_id=None) while staged
    rs_item = staged["items"][0]
    kf_item = staged["items"][1]
    assert rs_item["sku_id"] == rs_sku_id
    assert kf_item["sku_id"] is None

    # Verify stock is NOT mutated while staged
    assert get_sku(conn, rs_sku_id)["sealed_bottles"] == 295
    assert get_sku(conn, rs_sku_id)["open_ml"] == 570

    # Apply shortage patch: 1 case of Royal Stag 750ml did not arrive
    patched = apply_shortage_patches(
        conn,
        admin,
        invoice_id,
        [
            {
                "brand_query": "Royal Stag",
                "size_ml": 750,
                "missing_cases": 1,
                "missing_loose_bottles": 0,
                "shortage_status": "pending_delivery",
            }
        ],
    )
    patched_rs = patched["items"][0]
    assert patched_rs["received_cases"] == 19
    assert patched_rs["received_loose_bottles"] == 8
    assert patched_rs["shortage_bottles"] == 12
    assert patched_rs["shortage_status"] == "pending_delivery"

    # Invalid over-shortage patch raises ValueError cleanly
    with pytest.raises(ValueError):
        apply_shortage_patches(
            conn,
            admin,
            invoice_id,
            [{"invoice_item_id": rs_item["id"], "missing_cases": 25}],
        )

    # Stock STILL untouched before commit
    assert get_sku(conn, rs_sku_id)["sealed_bottles"] == 295
    assert get_sku(conn, rs_sku_id)["open_ml"] == 570

    # Commit staged invoice atomically
    committed = commit_staged_invoice(conn, admin, invoice_id, auto_create_missing_skus=True)
    assert committed["status"] == "committed"
    assert len(committed["created_skus"]) == 1

    # Re-committing an already committed invoice raises InvoiceStateError
    with pytest.raises(InvoiceStateError):
        commit_staged_invoice(conn, admin, invoice_id)

    # Verify Royal Stag stock: 295 + (19*12 + 8 = 236) = 531 -> 44 cases, 3 loose, 570ml open untouched
    rs_after_commit = get_sku(conn, rs_sku_id)
    assert rs_after_commit["sealed_bottles"] == 531
    assert rs_after_commit["sealed_bottles"] // 12 == 44
    assert rs_after_commit["sealed_bottles"] % 12 == 3
    assert rs_after_commit["open_ml"] == 570

    # Verify auto-created Kingfisher SKU got 10 cases = 120 sealed bottles and category 'Beer'
    kf_sku = get_sku(conn, committed["created_skus"][0])
    assert kf_sku["brand_name"] == "Kingfisher Strong Beer"
    assert kf_sku["category"] == "Beer"
    assert kf_sku["sealed_bottles"] == 120

    # Verify KSBCL debit recorded in ledger_entries
    debit_row = conn.execute(
        "SELECT * FROM ledger_entries WHERE category = 'ksbcl_purchase' AND reference_id = ?;",
        ("KSBCL/2026/004512",),
    ).fetchone()
    assert debit_row is not None
    assert debit_row["entry_type"] == "debit"
    assert debit_row["amount"] == 150035.50

    # Verify 12 bottles pending delivery
    pending = get_pending_shortages(conn)
    assert len(pending) == 1
    assert pending[0]["invoice_item_id"] == rs_item["id"]
    assert pending[0]["shortage_bottles"] == 12
    assert pending[0]["shortage_status"] == "pending_delivery"

    # Scenario 4: Resolve shortage later (1 delayed case arrives)
    resolved = resolve_shortage(conn, admin, rs_item["id"], arrived_cases=1, arrived_loose=0)
    assert resolved["cases"] == 45
    assert resolved["loose_bottles"] == 3
    assert resolved["total_sealed_bottles"] == 543
    assert resolved["open_ml"] == 570
    assert resolved["remaining_shortage_bottles"] == 0
    assert resolved["shortage_status"] == "resolved"

    rs_final = get_sku(conn, rs_sku_id)
    assert rs_final["sealed_bottles"] == 543
    assert rs_final["open_ml"] == 570
    assert get_pending_shortages(conn) == []


def test_5_and_6_ledger_consumables_and_monthly_pdf_excel_reports(phase2_ctx) -> None:
    """Scenarios 5 & 6: Ledger + consumables math, then generate & verify Monthly PDF & Excel."""
    conn, admin, cashier, tmp_path = phase2_ctx
    now = datetime.now(timezone.utc)
    year, month = now.year, now.month

    # 1. Seed liquor SKUs, prices, and stock via KSBCL invoice (with a pending shortage so PDF shows it!)
    rs_sku = add_sku(
        conn,
        admin,
        brand_name="Royal Stag Deluxe Whisky",
        size_ml=750,
        category="Whisky",
        ksbcl_code="0866",
    )
    pdf_inv = _generate_ksbcl_invoice_pdf(
        tmp_path / "ksbcl_monthly.pdf",
        invoice_no="KSBCL/2026/009901",
        invoice_date=f"05-{month:02d}-{year:04d}",
        tcs_amount=500.00,
        total_amount=50000.00,
        rows=[
            ["1", "Royal Stag Deluxe Whisky 750ML(0866)", "12", "5", "0", "8,000.00", "40,000.00"],
            ["2", "Kingfisher Strong Beer 650ML(1102)", "12", "5", "0", "1,900.00", "9,500.00"],
        ],
    )
    staged = stage_ksbcl_invoice(conn, admin, pdf_inv)
    apply_shortage_patches(
        conn,
        admin,
        staged["id"],
        [{"brand_query": "Kingfisher", "size_ml": 650, "missing_cases": 1, "shortage_status": "pending_delivery"}],
    )
    commit_staged_invoice(conn, admin, staged["id"], auto_create_missing_skus=True)

    # 2. Record Cash & UPI sales
    set_price(conn, admin, rs_sku, pour_ml=180, selling_price=300.0)
    set_price(conn, admin, rs_sku, pour_ml=750, selling_price=1100.0)
    record_sale(conn, cashier, rs_sku, pour_ml=180, quantity=2, payment_mode="cash")   # ₹600
    record_sale(conn, cashier, rs_sku, pour_ml=750, quantity=3, payment_mode="upi")    # ₹3300

    # 3. Record operating expense debit (electricity)
    add_ledger_entry(
        conn,
        admin,
        entry_type="debit",
        category="electricity",
        amount=4200.0,
        payment_mode="upi",
        description="BESCOM monthly power bill",
    )

    # 4. Consumables: Mineral Water 1L stock-in (100 bottles @ ₹1000 restock cost) and sales (-35 bottles @ ₹700)
    water_id = add_consumable(conn, admin, name="Mineral Water 1L", unit="bottles", initial_qty=20, unit_price=20.0)
    adjust_consumable(conn, admin, water_id, qty_delta=100, reason="Wholesale water crates", amount=1000.0)
    adjust_consumable(conn, cashier, water_id, qty_delta=-35, reason="Bar counter water sales", amount=700.0)

    # Attempting to consume more than remaining (85) fails cleanly
    with pytest.raises(ValueError):
        adjust_consumable(conn, cashier, water_id, qty_delta=-90, reason="Over-consumption")

    # 5. Verify exact deterministic monthly summary math
    summary = get_monthly_summary(conn, year, month)
    assert summary["sales_by_mode"]["cash"] == 600.0
    assert summary["sales_by_mode"]["upi"] == 3300.0
    assert summary["sales_by_mode"]["card"] == 0.0
    assert summary["sales_by_mode"]["credit"] == 0.0
    assert summary["sales_by_mode"]["total_sales"] == 3900.0

    # Total credits = 600 + 3300 (liquor) + 700 (water sales) = 4600.0
    assert summary["total_credits"] == 4600.0
    # KSBCL purchases = 50000.0; Operating expenses = 4200 (electricity) + 1000 (water restock) = 5200.0
    assert summary["ksbcl_purchases"] == 50000.0
    assert summary["operating_expenses"] == 5200.0
    assert summary["total_debits"] == 55200.0
    assert summary["net_balance"] == -50600.0

    # Water balance: 20 initial + 100 restocked - 35 sold = 85 remaining
    assert len(summary["consumables_summary"]) == 1
    water_row = summary["consumables_summary"][0]
    assert water_row["name"] == "Mineral Water 1L"
    assert water_row["current_qty"] == 85
    assert water_row["monthly_added"] == 120
    assert water_row["monthly_used"] == 35

    # Pending shortage present for Kingfisher (12 bottles)
    assert len(summary["pending_shortages"]) == 1
    assert summary["pending_shortages"][0]["shortage_bottles"] == 12

    # 6. Generate Monthly Master PDF & Monthly Excel into isolated exports dir
    pdf_out = generate_monthly_pdf(conn, year, month)
    xlsx_out = generate_monthly_excel(conn, year, month)

    assert pdf_out.exists() and pdf_out.stat().st_size > 1000
    assert pdf_out.parent == get_exports_dir()
    assert xlsx_out.exists() and xlsx_out.stat().st_size > 1000
    assert xlsx_out.parent == get_exports_dir()

    # Verify Excel workbook contains all 5 sheets and exact summary figures
    wb = openpyxl.load_workbook(str(xlsx_out))
    try:
        assert wb.sheetnames == [
            "Summary",
            "Stock_Reconciliation",
            "Ledger",
            "Consumables",
            "Pending_Shortages",
        ]
        summary_dict = {
            row[0]: row[1] for row in wb["Summary"].iter_rows(min_row=2, values_only=True)
        }
        assert summary_dict["Total Liquor Sales (INR)"] == 3900.0
        assert summary_dict["Total Credits (INR)"] == 4600.0
        assert summary_dict["KSBCL Purchases Debit (INR)"] == 50000.0
        assert summary_dict["Operating Expenses Debit (INR)"] == 5200.0
        assert summary_dict["Net Balance (INR)"] == -50600.0

        cons_rows = list(wb["Consumables"].iter_rows(min_row=2, values_only=True))
        assert cons_rows[0][0] == "Mineral Water 1L"
        assert cons_rows[0][4] == 85
    finally:
        wb.close()

    # Verify PDF text read back via pdfplumber has title, brands, water balance, and clean ₹ figures
    with pdfplumber.open(str(pdf_out)) as pdf:
        extracted_text = "\n".join((page.extract_text() or "") for page in pdf.pages)

    assert f"Yellappa Bar — Monthly Statement ({summary['month_label']})" in extracted_text
    assert "Royal Stag Deluxe Whisky" in extracted_text
    assert "Kingfisher Strong Beer" in extracted_text
    assert "Mineral Water 1L" in extracted_text
    assert "85 bottles" in extracted_text
    assert "₹3,900.00" in extracted_text
    assert "₹50,000.00" in extracted_text
    assert "-₹50,600.00" in extracted_text
    assert "■" not in extracted_text
