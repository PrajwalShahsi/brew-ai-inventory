"""Offline ReportLab Monthly Statement PDF generator & openpyxl Excel exporter."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

import matplotlib
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import registerFontFamily
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from core.inventory_engine import format_stock_display
from core.ledger_engine import get_monthly_summary
from core.paths import get_exports_dir

_FONT_REGULAR_NAME = "DejaVuSans"
_FONT_BOLD_NAME = "DejaVuSans-Bold"
_FONTS_REGISTERED = False
_UNICODE_FONT_AVAILABLE = False


def _ensure_unicode_fonts() -> tuple[str, str, str]:
    """Register DejaVuSans fonts from matplotlib so ``₹`` renders cleanly without glyphs breaking.

    Returns ``(regular_font, bold_font, currency_symbol)``.
    """
    global _FONTS_REGISTERED, _UNICODE_FONT_AVAILABLE
    if not _FONTS_REGISTERED:
        ttf_dir = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        regular_ttf = ttf_dir / "DejaVuSans.ttf"
        bold_ttf = ttf_dir / "DejaVuSans-Bold.ttf"
        if regular_ttf.exists():
            pdfmetrics.registerFont(TTFont(_FONT_REGULAR_NAME, str(regular_ttf)))
            if bold_ttf.exists():
                pdfmetrics.registerFont(TTFont(_FONT_BOLD_NAME, str(bold_ttf)))
                registerFontFamily(
                    _FONT_REGULAR_NAME,
                    normal=_FONT_REGULAR_NAME,
                    bold=_FONT_BOLD_NAME,
                )
            else:
                pdfmetrics.registerFont(TTFont(_FONT_BOLD_NAME, str(regular_ttf)))
            _UNICODE_FONT_AVAILABLE = True
        _FONTS_REGISTERED = True

    if _UNICODE_FONT_AVAILABLE:
        return _FONT_REGULAR_NAME, _FONT_BOLD_NAME, "₹"
    return "Helvetica", "Helvetica-Bold", "Rs."


def _fmt_money(amount: float, symbol: str) -> str:
    if amount < 0:
        return f"-{symbol}{abs(amount):,.2f}"
    return f"{symbol}{amount:,.2f}"


def _fmt_cases_btls(sealed_bottles: int, bottles_per_case: int, open_ml: int = 0) -> str:
    return format_stock_display(sealed_bottles, bottles_per_case, open_ml)["display"]


def _fmt_sold_ml(sold_ml: int, size_ml: int) -> str:
    if sold_ml <= 0:
        return "0 ml"
    full_eq = sold_ml // size_ml
    rem_ml = sold_ml % size_ml
    if full_eq > 0 and rem_ml > 0:
        return f"{sold_ml} ml ({full_eq}B + {rem_ml}ml)"
    if full_eq > 0:
        return f"{sold_ml} ml ({full_eq}B)"
    return f"{sold_ml} ml"


def generate_monthly_pdf(
    conn: sqlite3.Connection,
    year: int,
    month: int,
    output_path: Path | str | None = None,
) -> Path:
    """Generate the A4 landscape Monthly Statement PDF for Yellappa Bar."""
    summary = get_monthly_summary(conn, year, month)
    font_reg, font_bold, currency = _ensure_unicode_fonts()

    if output_path is None:
        resolved_out = get_exports_dir() / f"yellappa_monthly_statement_{year:04d}_{month:02d}.pdf"
    else:
        resolved_out = Path(output_path)
    resolved_out.parent.mkdir(parents=True, exist_ok=True)

    base_styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "BrewTitle",
        parent=base_styles["Title"],
        fontName=font_bold,
        fontSize=15,
        leading=19,
        textColor=colors.HexColor("#1B2A4A"),
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "BrewSubtitle",
        parent=base_styles["Normal"],
        fontName=font_reg,
        fontSize=9,
        textColor=colors.HexColor("#4A5568"),
        spaceAfter=10,
    )
    heading_style = ParagraphStyle(
        "BrewHeading",
        parent=base_styles["Heading2"],
        fontName=font_bold,
        fontSize=11,
        leading=14,
        textColor=colors.HexColor("#1B2A4A"),
        spaceBefore=10,
        spaceAfter=4,
    )
    footer_style = ParagraphStyle(
        "BrewFooter",
        parent=base_styles["Normal"],
        fontName=font_reg,
        fontSize=8,
        textColor=colors.HexColor("#64748B"),
        spaceBefore=12,
    )
    cell_style = ParagraphStyle(
        "BrewCell",
        parent=base_styles["Normal"],
        fontName=font_reg,
        fontSize=8,
        leading=10,
    )

    story: list[Any] = []
    story.append(
        Paragraph(
            f"Yellappa Bar — Monthly Statement ({summary['month_label']})",
            title_style,
        )
    )
    story.append(
        Paragraph(
            f"Statement Period: {summary['month_prefix']} | 100% Offline Deterministic Ledger Report",
            subtitle_style,
        )
    )

    header_bg = colors.HexColor("#1B2A4A")
    alt_row_bg = colors.HexColor("#F4F6FA")
    grid_color = colors.HexColor("#CBD5E1")

    def _styled_table(data: list[list[Any]], col_widths: list[float]) -> Table:
        tbl = Table(data, colWidths=col_widths, repeatRows=1)
        tbl.setStyle(
            TableStyle(
                [
                    ("FONTNAME", (0, 0), (-1, 0), font_bold),
                    ("FONTSIZE", (0, 0), (-1, 0), 8.5),
                    ("BACKGROUND", (0, 0), (-1, 0), header_bg),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 1), (-1, -1), font_reg),
                    ("FONTSIZE", (0, 1), (-1, -1), 8),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, alt_row_bg]),
                    ("GRID", (0, 0), (-1, -1), 0.4, grid_color),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        return tbl

    # 1. Financial Summary
    story.append(Paragraph("1. Financial Summary", heading_style))
    sbm = summary["sales_by_mode"]
    fin_rows = [
        ["Metric", "Amount", "Metric", "Amount"],
        ["Cash Sales", _fmt_money(sbm["cash"], currency), "Total Credits", _fmt_money(summary["total_credits"], currency)],
        ["UPI Sales", _fmt_money(sbm["upi"], currency), "KSBCL Purchases (Debit)", _fmt_money(summary["ksbcl_purchases"], currency)],
        ["Card Sales", _fmt_money(sbm["card"], currency), "Operating Expenses (Debit)", _fmt_money(summary["operating_expenses"], currency)],
        ["Credit Sales", _fmt_money(sbm["credit"], currency), "Total Debits", _fmt_money(summary["total_debits"], currency)],
        ["Total Liquor Sales", _fmt_money(sbm["total_sales"], currency), "Net Balance (Credits - Debits)", _fmt_money(summary["net_balance"], currency)],
    ]
    story.append(_styled_table(fin_rows, [68 * mm, 68 * mm, 68 * mm, 68 * mm]))

    # 2. Excise-Style Stock Reconciliation
    story.append(Paragraph("2. Excise-Style Stock Reconciliation", heading_style))
    stock_rows: list[list[Any]] = [
        [
            "Brand",
            "Size (ml)",
            "Opening Stock",
            "Received (Btls)",
            "Sold (ml / Eq. Btls)",
            "Closing Stock",
            "Revenue",
        ]
    ]
    for item in summary["stock_reconciliation"]:
        stock_rows.append(
            [
                Paragraph(item["brand_name"], cell_style),
                str(item["size_ml"]),
                _fmt_cases_btls(item["opening_sealed"], item["bottles_per_case"], item["opening_open_ml"]),
                f"{item['received_bottles']} Btls",
                _fmt_sold_ml(item["sold_ml"], item["size_ml"]),
                _fmt_cases_btls(item["closing_sealed"], item["bottles_per_case"], item["closing_open_ml"]),
                _fmt_money(item["revenue"], currency),
            ]
        )
    if len(stock_rows) == 1:
        stock_rows.append(["No SKU activity recorded", "-", "-", "-", "-", "-", _fmt_money(0.0, currency)])
    story.append(
        _styled_table(
            stock_rows,
            [62 * mm, 18 * mm, 44 * mm, 24 * mm, 40 * mm, 56 * mm, 28 * mm],
        )
    )

    # 3. Consumables & Water Balance
    story.append(Paragraph("3. Consumables & Water Balance", heading_style))
    cons_rows: list[list[Any]] = [
        ["Consumable", "Unit", "Monthly Added", "Monthly Used", "Remaining Balance", "Unit Price"]
    ]
    for c in summary["consumables_summary"]:
        cons_rows.append(
            [
                Paragraph(c["name"], cell_style),
                c["unit"],
                str(c["monthly_added"]),
                str(c["monthly_used"]),
                f"{c['current_qty']} {c['unit']}",
                _fmt_money(c["unit_price"], currency),
            ]
        )
    if len(cons_rows) == 1:
        cons_rows.append(["No consumables configured", "-", "0", "0", "0", _fmt_money(0.0, currency)])
    story.append(
        _styled_table(cons_rows, [82 * mm, 30 * mm, 38 * mm, 38 * mm, 46 * mm, 38 * mm])
    )

    # 4. Pending KSBCL Shortages (if any)
    next_section = 4
    if summary["pending_shortages"]:
        story.append(Paragraph(f"{next_section}. Pending KSBCL Shortages", heading_style))
        next_section += 1
        short_rows: list[list[Any]] = [
            ["Invoice No", "Invoice Date", "Brand / Item", "Size (ml)", "Billed", "Received", "Shortage (Btls)", "Status"]
        ]
        for sh in summary["pending_shortages"]:
            short_rows.append(
                [
                    str(sh["invoice_no"]),
                    str(sh["invoice_date"]),
                    Paragraph(str(sh["brand_name"]), cell_style),
                    str(sh["size_ml"]),
                    f"{sh['billed_cases']}c + {sh['billed_loose_bottles']}b",
                    f"{sh['received_cases']}c + {sh['received_loose_bottles']}b",
                    str(sh["shortage_bottles"]),
                    str(sh["shortage_status"]),
                ]
            )
        story.append(
            _styled_table(
                short_rows,
                [36 * mm, 26 * mm, 66 * mm, 20 * mm, 28 * mm, 28 * mm, 32 * mm, 36 * mm],
            )
        )

    # 5. Voids, Replacements & Wastage Audit (when reversals exist)
    reversals = summary.get("reversals_summary", {}).get("items", [])
    if reversals:
        story.append(Paragraph(f"{next_section}. Voids, Replacements &amp; Wastage Audit", heading_style))
        rev_rows: list[list[Any]] = [
            ["Date", "Sale #", "Brand / Pour", "Type", "Reason", "Stock", "Amount", "Cashier", "Authorized By"]
        ]
        for rev in reversals:
            stock_txt = "Restocked" if int(rev["restocked"]) else "Wastage"
            rev_rows.append(
                [
                    str(rev.get("reversed_at") or rev["sold_at"])[:10],
                    f"#{rev['sale_id']}",
                    Paragraph(f"{rev['original_brand']} ({rev['pour_ml']}ml x {rev['quantity']})", cell_style),
                    str(rev["status"]).upper(),
                    Paragraph(str(rev.get("void_reason") or "—"), cell_style),
                    stock_txt,
                    _fmt_money(float(rev["original_amount"]), currency),
                    str(rev.get("cashier_username") or "—"),
                    str(rev.get("authorizer_username") or "—"),
                ]
            )
        story.append(
            _styled_table(
                rev_rows,
                [24 * mm, 16 * mm, 56 * mm, 22 * mm, 46 * mm, 22 * mm, 28 * mm, 28 * mm, 30 * mm],
            )
        )

    # Footer
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    story.append(Spacer(1, 6))
    story.append(
        Paragraph(
            f"Generated on {generated_at} | Yellappa Bar",
            footer_style,
        )
    )

    doc = SimpleDocTemplate(
        str(resolved_out),
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title=f"Yellappa Bar Monthly Statement ({summary['month_label']})",
    )
    doc.build(story)
    return resolved_out


def _style_excel_sheet(ws: Any) -> None:
    header_fill = PatternFill(start_color="1B2A4A", end_color="1B2A4A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    ws.freeze_panes = "A2"

    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for col_idx in range(1, ws.max_column + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 0
        for row_idx in range(1, ws.max_row + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, len(str(val)))
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 48)


def generate_monthly_excel(
    conn: sqlite3.Connection,
    year: int,
    month: int,
    output_path: Path | str | None = None,
) -> Path:
    """Export the Monthly Statement to a styled multi-sheet Excel workbook."""
    summary = get_monthly_summary(conn, year, month)
    if output_path is None:
        resolved_out = get_exports_dir() / f"yellappa_monthly_statement_{year:04d}_{month:02d}.xlsx"
    else:
        resolved_out = Path(output_path)
    resolved_out.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()

    # Sheet 1: Summary
    ws_summary = wb.active
    ws_summary.title = "Summary"
    sbm = summary["sales_by_mode"]
    ws_summary.append(["Metric", "Value"])
    summary_rows = [
        ("Establishment", "Yellappa Bar"),
        ("Statement Period", summary["month_label"]),
        ("Cash Sales (INR)", sbm["cash"]),
        ("UPI Sales (INR)", sbm["upi"]),
        ("Card Sales (INR)", sbm["card"]),
        ("Credit Sales (INR)", sbm["credit"]),
        ("Total Liquor Sales (INR)", sbm["total_sales"]),
        ("Total Credits (INR)", summary["total_credits"]),
        ("KSBCL Purchases Debit (INR)", summary["ksbcl_purchases"]),
        ("Operating Expenses Debit (INR)", summary["operating_expenses"]),
        ("Total Debits (INR)", summary["total_debits"]),
        ("Net Balance (INR)", summary["net_balance"]),
    ]
    for row in summary_rows:
        ws_summary.append(list(row))
    _style_excel_sheet(ws_summary)

    # Sheet 2: Stock_Reconciliation
    ws_stock = wb.create_sheet("Stock_Reconciliation")
    ws_stock.append(
        [
            "Brand",
            "Category",
            "Size (ml)",
            "Btls/Case",
            "Opening Stock",
            "Opening Sealed",
            "Opening Open (ml)",
            "Received (Btls)",
            "Sold (ml)",
            "Closing Stock",
            "Closing Sealed",
            "Closing Open (ml)",
            "Revenue (INR)",
        ]
    )
    for item in summary["stock_reconciliation"]:
        ws_stock.append(
            [
                item["brand_name"],
                item["category"],
                item["size_ml"],
                item["bottles_per_case"],
                _fmt_cases_btls(item["opening_sealed"], item["bottles_per_case"], item["opening_open_ml"]),
                item["opening_sealed"],
                item["opening_open_ml"],
                item["received_bottles"],
                item["sold_ml"],
                _fmt_cases_btls(item["closing_sealed"], item["bottles_per_case"], item["closing_open_ml"]),
                item["closing_sealed"],
                item["closing_open_ml"],
                item["revenue"],
            ]
        )
    _style_excel_sheet(ws_stock)

    # Sheet 3: Ledger
    ws_ledger = wb.create_sheet("Ledger")
    ws_ledger.append(
        ["ID", "Entry Date", "Type", "Category", "Payment Mode", "Amount (INR)", "Description", "Reference", "Created By"]
    )
    for entry in summary["ledger_entries"]:
        ws_ledger.append(
            [
                entry["id"],
                entry["entry_date"],
                entry["entry_type"],
                entry["category"],
                entry["payment_mode"],
                entry["amount"],
                entry["description"],
                entry["reference_id"],
                entry.get("created_by_username") or entry["created_by"],
            ]
        )
    _style_excel_sheet(ws_ledger)

    # Sheet 4: Consumables
    ws_cons = wb.create_sheet("Consumables")
    ws_cons.append(
        ["Consumable", "Unit", "Monthly Added", "Monthly Used", "Remaining Qty", "Unit Price (INR)", "Monthly Sales (INR)", "Monthly Restock Cost (INR)"]
    )
    for c in summary["consumables_summary"]:
        ws_cons.append(
            [
                c["name"],
                c["unit"],
                c["monthly_added"],
                c["monthly_used"],
                c["current_qty"],
                c["unit_price"],
                c["monthly_sales_amount"],
                c["monthly_restock_cost"],
            ]
        )
    _style_excel_sheet(ws_cons)

    # Sheet 5: Pending_Shortages
    ws_short = wb.create_sheet("Pending_Shortages")
    ws_short.append(
        ["Invoice No", "Invoice Date", "Brand / Item", "Size (ml)", "Billed Cases", "Billed Loose", "Received Cases", "Received Loose", "Shortage (Btls)", "Status"]
    )
    for sh in summary["pending_shortages"]:
        ws_short.append(
            [
                sh["invoice_no"],
                sh["invoice_date"],
                sh["brand_name"],
                sh["size_ml"],
                sh["billed_cases"],
                sh["billed_loose_bottles"],
                sh["received_cases"],
                sh["received_loose_bottles"],
                sh["shortage_bottles"],
                sh["shortage_status"],
            ]
        )
    _style_excel_sheet(ws_short)

    # Sheet 6: Voids_Replacements (included whenever reversals exist in the month)
    reversal_items = summary.get("reversals_summary", {}).get("items", [])
    if reversal_items:
        ws_rev = wb.create_sheet("Voids_Replacements")
        ws_rev.append(
            [
                "Sale ID",
                "Reversed At",
                "Brand",
                "Size (ml)",
                "Pour (ml)",
                "Qty",
                "Status",
                "Reason",
                "Restocked",
                "Amount (INR)",
                "Payment Mode",
                "Cashier",
                "Authorized By",
                "Replaced By Sale ID",
            ]
        )
        for rev in reversal_items:
            ws_rev.append(
                [
                    rev["sale_id"],
                    rev.get("reversed_at") or rev["sold_at"],
                    rev["original_brand"],
                    rev["original_size_ml"],
                    rev["pour_ml"],
                    rev["quantity"],
                    str(rev["status"]).upper(),
                    rev.get("void_reason") or "",
                    "Yes" if int(rev["restocked"]) else "No (Wastage)",
                    rev["original_amount"],
                    rev["payment_mode"],
                    rev.get("cashier_username") or "",
                    rev.get("authorizer_username") or "",
                    rev.get("replaced_by_sale_id") or "",
                ]
            )
        _style_excel_sheet(ws_rev)

    wb.save(str(resolved_out))
    return resolved_out
