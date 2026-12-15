"""Offline Karnataka KSBCL Bill of Invoice PDF parser & staged stock-in workflow."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import sqlite3
from typing import Any

import pdfplumber

from core.auth import AuthSession, require_admin
from core.db import atomic_transaction, utc_now_iso
from core.inventory_engine import (
    KSBCL_DEFAULT_BOTTLES_PER_CASE,
    KSBCL_DEFAULT_PACK_SIZES,
    add_sku,
)


class KsbclParserError(Exception):
    """Base error raised when parsing or processing KSBCL invoices fails."""


class DuplicateInvoiceError(KsbclParserError):
    """Raised when attempting to stage an invoice whose invoice_no already exists."""


class InvoiceStateError(KsbclParserError):
    """Raised when an operation is invalid for the invoice's current status."""


_SIZE_PACK_RE = re.compile(
    r"(?P<val>\d{2,4})\s*ML\s*[×xX*]\s*(?P<pack>\d{1,3})"
    r"(?:\s*(?:P\.?\s*Btls?|Btls?|Bottles?|Cans?|Packs?|Pet|Tetra))?",
    re.IGNORECASE,
)
_SIZE_ML_RE = re.compile(r"(?P<val>\d{2,4})\s*ML\b", re.IGNORECASE)
_SIZE_LTR_RE = re.compile(r"(?P<val>\d+(?:\.\d+)?)\s*(?:L|LTR|LITRE|LITER)\b", re.IGNORECASE)
_CODE_PAREN_RE = re.compile(r"\(\s*([A-Za-z0-9_-]{2,12})\s*\)")
_NUM_RE = re.compile(r"[\d,]+(?:\.\d+)?")


def _unwrap_numeric_cell(raw: str | None) -> str:
    """Rejoin numbers split across wrapped PDF lines (e.g. '4457.0\\n3' -> '4457.03')."""
    if raw is None:
        return ""
    return re.sub(r"\s+", "", str(raw)).strip()


def _unwrap_item_code_cell(raw: str | None) -> str | None:
    """Normalize stacked multi-line KSBCL item codes (e.g. '002404\\n502404' -> '002404/502404')."""
    if raw is None:
        return None
    parts = [re.sub(r"\s+", "", line).strip() for line in str(raw).splitlines()]
    non_empty = [p for p in parts if p]
    if not non_empty:
        return None
    return "/".join(non_empty)


def extract_pack_size_from_name(raw_name: str) -> int | None:
    """Extract explicit bottles-per-case from KSBCL item names like '1000ML×9P.Btls' or '250MLx36Btls'."""
    text = re.sub(r"\s+", " ", (raw_name or "")).strip()
    match = _SIZE_PACK_RE.search(text)
    if match:
        pack = int(match.group("pack"))
        return pack if pack > 0 else None
    return None


def _require_exact_int(value: Any, field_name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an exact integer, got {type(value).__name__}.")
    if value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {value}.")
    return value


def _parse_float(raw: str | None, default: float = 0.0) -> float:
    if raw is None:
        return default
    cleaned = str(raw).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    match = _NUM_RE.search(cleaned)
    if not match:
        return default
    return float(match.group(0).replace(",", ""))


def _parse_int(raw: str | None, default: int = 0) -> int:
    if raw is None:
        return default
    cleaned = str(raw).replace(",", "").strip()
    match = re.search(r"\d+", cleaned)
    return int(match.group(0)) if match else default


def _normalize_date(raw_date: str | None) -> str:
    if not raw_date:
        return utc_now_iso()[:10]
    cleaned = raw_date.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d/%b/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return cleaned


def normalize_ksbcl_item_name(raw_name: str) -> dict[str, Any]:
    """Normalize a KSBCL line item name into ``brand_name``, ``size_ml``, and ``ksbcl_code``.

    Example:
        ``"Royal Stag Deluxe Whisky 750ML(0866)"`` ->
        ``{"brand_name": "Royal Stag Deluxe Whisky", "size_ml": 750, "ksbcl_code": "0866"}``
    """
    text = re.sub(r"\s+", " ", (raw_name or "")).strip()
    ksbcl_code: str | None = None
    size_ml: int | None = None

    code_matches = _CODE_PAREN_RE.findall(text)
    if code_matches:
        ksbcl_code = code_matches[-1].strip()
        text = _CODE_PAREN_RE.sub("", text).strip()

    pack_match = _SIZE_PACK_RE.search(text)
    if pack_match:
        size_ml = int(pack_match.group("val"))
        text = (text[: pack_match.start()] + " " + text[pack_match.end() :]).strip()
    else:
        ml_match = _SIZE_ML_RE.search(text)
        if ml_match:
            size_ml = int(ml_match.group("val"))
            text = (text[: ml_match.start()] + " " + text[ml_match.end() :]).strip()
        else:
            ltr_match = _SIZE_LTR_RE.search(text)
            if ltr_match:
                size_ml = int(round(float(ltr_match.group("val")) * 1000))
                text = (text[: ltr_match.start()] + " " + text[ltr_match.end() :]).strip()

    brand_name = re.sub(r"\s+", " ", text).strip(" -,:;/")
    return {
        "brand_name": brand_name or raw_name.strip(),
        "size_ml": size_ml,
        "ksbcl_code": ksbcl_code,
    }


def infer_category(brand_name: str) -> str:
    """Infer a valid SKU category from a brand name, falling back to ``'Other'``."""
    lower = (brand_name or "").lower()
    if any(k in lower for k in ("whisky", "whiskey", "scotch", "malt", "bourbon")):
        return "Whisky"
    if any(k in lower for k in ("brandy", "cognac")):
        return "Brandy"
    if "rum" in lower:
        return "Rum"
    if "vodka" in lower:
        return "Vodka"
    if re.search(r"\bgin\b", lower):
        return "Gin"
    if any(k in lower for k in ("wine", "champagne", "shiraz", "merlot", "cabernet")):
        return "Wine"
    if any(k in lower for k in ("beer", "lager", "stout", "draught", "breezer", "ale")):
        return "Beer"
    return "Other"


def _infer_bpc(size_ml: int, explicit_bpc: int | None = None) -> int:
    if explicit_bpc is not None and explicit_bpc > 0:
        return explicit_bpc
    return KSBCL_DEFAULT_PACK_SIZES.get(size_ml, KSBCL_DEFAULT_BOTTLES_PER_CASE.get(size_ml, 12))


def _extract_headers(full_text: str) -> dict[str, Any]:
    invoice_no = ""
    for pattern in (
        r"Invoice\s*(?:No|Number|#)\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
        r"Inv\.?\s*No\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
        r"(?:Sales\s*)?Indent\s*(?:No|Number|#)\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
        r"Confirmation\s*(?:No|Number|#)\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
        r"Bill\s*No\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
    ):
        m = re.search(pattern, full_text, re.IGNORECASE)
        if m:
            invoice_no = m.group(1).strip()
            break

    invoice_date_raw: str | None = None
    for pattern in (
        r"(?:Invoice|Indent|Confirmation)\s*Date\s*[:\-]?\s*(\d{2,4}[-/.]\d{2}[-/.]\d{2,4}|\d{1,2}[-/][A-Za-z]{3}[-/]\d{4})",
        r"(?:Bill\s*)?Date\s*[:\-]?\s*(\d{2,4}[-/.]\d{2}[-/.]\d{2,4}|\d{1,2}[-/][A-Za-z]{3}[-/]\d{4})",
    ):
        m = re.search(pattern, full_text, re.IGNORECASE)
        if m:
            invoice_date_raw = m.group(1).strip()
            break

    permit_no: str | None = None
    for pattern in (
        r"Permit\s*(?:No|Number|#)\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
        r"TP\s*No\.?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_]{2,})",
    ):
        m = re.search(pattern, full_text, re.IGNORECASE)
        if m:
            permit_no = m.group(1).strip()
            break

    tcs_amount = 0.0
    m_tcs = re.search(
        r"\bTCS(?:\s*(?:Amount|Amt|@\s*[\d.]+%?))?\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
        full_text,
        re.IGNORECASE,
    )
    if m_tcs:
        tcs_amount = _parse_float(m_tcs.group(1), 0.0)

    total_amount: float | None = None
    for pattern in (
        r"(?:Net\s*)?Invoice\s*(?:Value|Total|Amount)\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
        r"(?:Total\s*)?(?:CNF|Confirmed)\s*(?:Value|Amount)\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
        r"Grand\s*Total\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
        r"Net\s*(?:Payable|Amount)\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
        r"Total\s*Amount\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
    ):
        m = re.search(pattern, full_text, re.IGNORECASE)
        if m:
            total_amount = _parse_float(m.group(1), 0.0)
            break

    return {
        "invoice_no": invoice_no,
        "invoice_date": _normalize_date(invoice_date_raw),
        "permit_no": permit_no,
        "tcs_amount": round(tcs_amount, 2),
        "total_amount": round(total_amount, 2) if total_amount is not None else None,
    }


def _identify_header_columns(row: list[str]) -> dict[str, int] | None:
    """Map semantic column roles from both 7/8-col Bill of Invoice and 10-col Indent Confirmation headers."""
    lowered = [re.sub(r"\s+", " ", (c or "")).strip().lower() for c in row]
    mapping: dict[str, int] = {}

    for idx, cell in enumerate(lowered):
        if not cell:
            continue
        if "rate" in cell and "rate_per_case" not in mapping:
            mapping["rate_per_case"] = idx
        elif ("cnf" in cell or "confirm" in cell) and any(k in cell for k in ("cb", "case")):
            mapping["cnf_cases"] = idx
        elif ("cnf" in cell or "confirm" in cell) and any(k in cell for k in ("btl", "loose", "bottle")):
            mapping["cnf_loose"] = idx
        elif ("cnf" in cell or "confirm" in cell) and any(k in cell for k in ("amount", "amt", "total", "value")):
            mapping["cnf_amount"] = idx
        elif "indent" in cell and any(k in cell for k in ("cb", "case")):
            mapping["billed_cases"] = idx
        elif "indent" in cell and any(k in cell for k in ("btl", "loose", "bottle")):
            mapping["billed_loose"] = idx
        elif "indent" in cell and any(k in cell for k in ("amount", "amt", "total", "value")):
            mapping["indent_amount"] = idx
        elif "item_name" not in mapping and any(
            k in cell for k in ("item", "brand", "particular", "description", "product")
        ) and "code" not in cell:
            mapping["item_name"] = idx
        elif "ksbcl_code" not in mapping and ("code" in cell or cell in ("sku", "item code")):
            mapping["ksbcl_code"] = idx
        elif "size_ml" not in mapping and any(k in cell for k in ("size", "ml", "pack")):
            mapping["size_ml"] = idx
        elif "bpc" not in mapping and any(k in cell for k in ("bpc", "per case", "btls/case", "qty/cb")):
            mapping["bpc"] = idx
        elif "billed_cases" not in mapping and any(k in cell for k in ("cb", "case")):
            mapping["billed_cases"] = idx
        elif "billed_loose" not in mapping and any(k in cell for k in ("btl", "loose", "bottle")):
            mapping["billed_loose"] = idx
        elif "line_total" not in mapping and any(k in cell for k in ("amount", "total", "value")):
            mapping["line_total"] = idx

    if "item_name" in mapping and (
        "billed_cases" in mapping
        or "cnf_cases" in mapping
        or "line_total" in mapping
        or "cnf_amount" in mapping
    ):
        return mapping
    return None


def _is_summary_or_empty_row(cells: list[str], item_col: int) -> bool:
    name = (cells[item_col] if item_col < len(cells) else "").strip()
    first_cell = (cells[0] if cells else "").strip().lower()
    if first_cell in ("total", "grand total", "sub total", "subtotal"):
        return True
    if not name:
        return True
    lower = name.lower()
    if any(
        lower.startswith(prefix)
        for prefix in ("total", "grand total", "sub total", "subtotal", "tcs", "round", "net ")
    ):
        return True
    joined = " ".join(c.strip().lower() for c in cells if c)
    if re.match(r"^(grand\s+)?total\b", joined):
        return True
    return False


def _parse_items_from_tables(tables: list[list[list[str | None]]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for table in tables:
        if not table or len(table) < 2:
            continue
        col_map: dict[str, int] | None = None
        start_idx = 0
        for r_idx, raw_row in enumerate(table):
            cells = [re.sub(r"\s+", " ", (c or "")).strip() for c in raw_row]
            detected = _identify_header_columns(cells)
            if detected is not None:
                col_map = detected
                start_idx = r_idx + 1
                break
        if col_map is None:
            continue

        item_col = col_map["item_name"]
        has_cnf = "cnf_cases" in col_map or "cnf_loose" in col_map

        for raw_row in table[start_idx:]:
            raw_cells = [c or "" for c in raw_row]
            cells = [re.sub(r"\s+", " ", c).strip() for c in raw_cells]
            if _is_summary_or_empty_row(cells, item_col):
                continue

            raw_item_name = cells[item_col]
            norm = normalize_ksbcl_item_name(raw_item_name)

            ksbcl_code = norm["ksbcl_code"]
            if not ksbcl_code and "ksbcl_code" in col_map and col_map["ksbcl_code"] < len(raw_cells):
                ksbcl_code = _unwrap_item_code_cell(raw_cells[col_map["ksbcl_code"]])

            size_ml = norm["size_ml"]
            if size_ml is None and "size_ml" in col_map and col_map["size_ml"] < len(cells):
                size_ml = _parse_int(_unwrap_numeric_cell(raw_cells[col_map["size_ml"]]), 0) or None
            if size_ml is None or size_ml <= 0:
                continue

            explicit_bpc: int | None = extract_pack_size_from_name(raw_item_name)
            if explicit_bpc is None and "bpc" in col_map and col_map["bpc"] < len(raw_cells):
                val = _parse_int(_unwrap_numeric_cell(raw_cells[col_map["bpc"]]), 0)
                explicit_bpc = val if val > 0 else None
            bottles_per_case = _infer_bpc(size_ml, explicit_bpc)

            billed_cases = 0
            billed_loose = 0
            if "billed_cases" in col_map and col_map["billed_cases"] < len(raw_cells):
                cases_raw = raw_cells[col_map["billed_cases"]]
                if "/" in cases_raw and "billed_loose" not in col_map:
                    parts = cases_raw.split("/", 1)
                    billed_cases = _parse_int(_unwrap_numeric_cell(parts[0]), 0)
                    billed_loose = _parse_int(_unwrap_numeric_cell(parts[1]), 0)
                else:
                    billed_cases = _parse_int(_unwrap_numeric_cell(cases_raw), 0)

            if "billed_loose" in col_map and col_map["billed_loose"] < len(raw_cells):
                billed_loose = _parse_int(_unwrap_numeric_cell(raw_cells[col_map["billed_loose"]]), 0)

            if has_cnf:
                received_cases = (
                    _parse_int(_unwrap_numeric_cell(raw_cells[col_map["cnf_cases"]]), 0)
                    if "cnf_cases" in col_map and col_map["cnf_cases"] < len(raw_cells)
                    else 0
                )
                received_loose = (
                    _parse_int(_unwrap_numeric_cell(raw_cells[col_map["cnf_loose"]]), 0)
                    if "cnf_loose" in col_map and col_map["cnf_loose"] < len(raw_cells)
                    else 0
                )
                indent_total = (billed_cases * bottles_per_case) + billed_loose
                cnf_total = (received_cases * bottles_per_case) + received_loose
                shortage_bottles = max(0, indent_total - cnf_total)
                shortage_status = "pending_delivery" if shortage_bottles > 0 else "none"
            else:
                received_cases = billed_cases
                received_loose = billed_loose
                shortage_bottles = 0
                shortage_status = "none"

            rate_per_case = 0.0
            if "rate_per_case" in col_map and col_map["rate_per_case"] < len(raw_cells):
                rate_per_case = round(
                    _parse_float(_unwrap_numeric_cell(raw_cells[col_map["rate_per_case"]]), 0.0), 2
                )

            line_total = 0.0
            if "cnf_amount" in col_map and col_map["cnf_amount"] < len(raw_cells):
                line_total = round(
                    _parse_float(_unwrap_numeric_cell(raw_cells[col_map["cnf_amount"]]), 0.0), 2
                )
            elif "line_total" in col_map and col_map["line_total"] < len(raw_cells):
                line_total = round(
                    _parse_float(_unwrap_numeric_cell(raw_cells[col_map["line_total"]]), 0.0), 2
                )
            elif "indent_amount" in col_map and col_map["indent_amount"] < len(raw_cells):
                line_total = round(
                    _parse_float(_unwrap_numeric_cell(raw_cells[col_map["indent_amount"]]), 0.0), 2
                )

            if (
                billed_cases == 0
                and billed_loose == 0
                and received_cases == 0
                and received_loose == 0
                and line_total == 0.0
            ):
                continue

            items.append(
                {
                    "raw_item_name": raw_item_name,
                    "brand_name": norm["brand_name"],
                    "ksbcl_code": ksbcl_code,
                    "size_ml": size_ml,
                    "bottles_per_case": bottles_per_case,
                    "billed_cases": billed_cases,
                    "billed_loose_bottles": billed_loose,
                    "received_cases": received_cases,
                    "received_loose_bottles": received_loose,
                    "shortage_bottles": shortage_bottles,
                    "shortage_status": shortage_status,
                    "rate_per_case": rate_per_case,
                    "line_total": line_total,
                }
            )
    return items


_LINE_FALLBACK_RE = re.compile(
    r"^(?:\d+\s+)?"
    r"(?P<name>.+?\d{2,4}\s*ML(?:\s*\([A-Za-z0-9_-]+\))?)\s+"
    r"(?P<cases>\d+)\s+"
    r"(?P<loose>\d+)\s+"
    r"(?P<rate>[\d,]+(?:\.\d{1,2})?)\s+"
    r"(?P<total>[\d,]+(?:\.\d{1,2})?)\s*$",
    re.IGNORECASE,
)


def _parse_items_from_text_fallback(full_text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for line in full_text.splitlines():
        stripped = re.sub(r"\s+", " ", line).strip()
        if not stripped:
            continue
        match = _LINE_FALLBACK_RE.match(stripped)
        if not match:
            continue
        raw_name = match.group("name").strip()
        norm = normalize_ksbcl_item_name(raw_name)
        size_ml = norm["size_ml"]
        if not size_ml:
            continue
        items.append(
            {
                "raw_item_name": raw_name,
                "brand_name": norm["brand_name"],
                "ksbcl_code": norm["ksbcl_code"],
                "size_ml": size_ml,
                "bottles_per_case": _infer_bpc(size_ml),
                "billed_cases": int(match.group("cases")),
                "billed_loose_bottles": int(match.group("loose")),
                "rate_per_case": round(_parse_float(match.group("rate"), 0.0), 2),
                "line_total": round(_parse_float(match.group("total"), 0.0), 2),
            }
        )
    return items


def parse_ksbcl_pdf(pdf_path: Path | str) -> dict[str, Any]:
    """Deterministically parse a Karnataka KSBCL Bill of Invoice PDF using ``pdfplumber``."""
    resolved = Path(pdf_path)
    if not resolved.exists():
        raise FileNotFoundError(f"KSBCL PDF not found: {resolved}")

    text_chunks: list[str] = []
    all_tables: list[list[list[str | None]]] = []

    with pdfplumber.open(str(resolved)) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text() or ""
            if page_text:
                text_chunks.append(page_text)
            tables = page.extract_tables() or []
            all_tables.extend(tables)

    full_text = "\n".join(text_chunks)
    headers = _extract_headers(full_text)
    items = _parse_items_from_tables(all_tables)
    if not items:
        items = _parse_items_from_text_fallback(full_text)

    if headers["total_amount"] is None:
        computed_total = sum(item["line_total"] for item in items) + headers["tcs_amount"]
        headers["total_amount"] = round(computed_total, 2)

    return {
        "invoice_no": headers["invoice_no"],
        "invoice_date": headers["invoice_date"],
        "permit_no": headers["permit_no"],
        "pdf_filename": resolved.name,
        "tcs_amount": headers["tcs_amount"],
        "total_amount": headers["total_amount"],
        "items": items,
    }


def _match_sku_id(
    conn: sqlite3.Connection,
    ksbcl_code: str | None,
    brand_name: str,
    size_ml: int,
) -> int | None:
    if ksbcl_code:
        row = conn.execute(
            "SELECT id FROM skus WHERE ksbcl_code = ? AND is_active = 1 LIMIT 1;",
            (ksbcl_code.strip(),),
        ).fetchone()
        if row is not None:
            return int(row["id"])

    row = conn.execute(
        """
        SELECT id FROM skus
        WHERE LOWER(TRIM(brand_name)) = LOWER(TRIM(?))
          AND size_ml = ?
          AND is_active = 1
        LIMIT 1;
        """,
        (brand_name, size_ml),
    ).fetchone()
    return int(row["id"]) if row is not None else None


def get_staged_invoice_details(conn: sqlite3.Connection, invoice_id: int) -> dict[str, Any]:
    """Return full header and line-item details for an invoice."""
    inv_row = conn.execute(
        "SELECT * FROM ksbcl_invoices WHERE id = ?;",
        (invoice_id,),
    ).fetchone()
    if inv_row is None:
        raise ValueError(f"KSBCL invoice id={invoice_id} not found.")

    item_rows = conn.execute(
        """
        SELECT i.*, s.brand_name AS matched_brand_name
        FROM ksbcl_invoice_items i
        LEFT JOIN skus s ON s.id = i.sku_id
        WHERE i.invoice_id = ?
        ORDER BY i.id ASC;
        """,
        (invoice_id,),
    ).fetchall()

    result = dict(inv_row)
    result["items"] = [dict(r) for r in item_rows]
    return result


def get_pending_shortages(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return all unresolved KSBCL shortage line items awaiting delivery."""
    rows = conn.execute(
        """
        SELECT
            i.id AS invoice_item_id,
            i.invoice_id,
            inv.invoice_no,
            inv.invoice_date,
            inv.permit_no,
            inv.status AS invoice_status,
            i.sku_id,
            COALESCE(s.brand_name, i.raw_item_name) AS brand_name,
            i.raw_item_name,
            i.size_ml,
            i.bottles_per_case,
            i.billed_cases,
            i.billed_loose_bottles,
            i.received_cases,
            i.received_loose_bottles,
            i.shortage_bottles,
            i.shortage_status
        FROM ksbcl_invoice_items i
        JOIN ksbcl_invoices inv ON inv.id = i.invoice_id
        LEFT JOIN skus s ON s.id = i.sku_id
        WHERE i.shortage_status = 'pending_delivery' AND i.shortage_bottles > 0
        ORDER BY inv.invoice_date ASC, i.id ASC;
        """
    ).fetchall()
    return [dict(r) for r in rows]


def stage_ksbcl_invoice(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    pdf_path: Path | str,
) -> dict[str, Any]:
    """Parse a KSBCL PDF and stage its invoice + items without mutating SKU stock (admin only)."""
    admin = require_admin(session)
    parsed = parse_ksbcl_pdf(pdf_path)

    invoice_no = (parsed.get("invoice_no") or "").strip()
    if not invoice_no:
        raise KsbclParserError(f"Could not extract invoice_no from PDF: {pdf_path}")
    if not parsed["items"]:
        raise KsbclParserError(f"No line items could be extracted from PDF: {pdf_path}")

    with atomic_transaction(conn):
        existing = conn.execute(
            "SELECT id, status FROM ksbcl_invoices WHERE invoice_no = ?;",
            (invoice_no,),
        ).fetchone()
        if existing is not None:
            raise DuplicateInvoiceError(
                f"KSBCL invoice {invoice_no!r} already exists (id={existing['id']}, status={existing['status']})."
            )

        cursor = conn.execute(
            """
            INSERT INTO ksbcl_invoices (
                invoice_no, invoice_date, permit_no, pdf_filename,
                total_amount, tcs_amount, status, uploaded_by, committed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'staged', ?, NULL);
            """,
            (
                invoice_no,
                parsed["invoice_date"],
                parsed["permit_no"],
                parsed["pdf_filename"],
                float(parsed["total_amount"]),
                float(parsed["tcs_amount"]),
                admin.user_id,
            ),
        )
        invoice_id = int(cursor.lastrowid)

        for item in parsed["items"]:
            sku_id = _match_sku_id(
                conn,
                ksbcl_code=item["ksbcl_code"],
                brand_name=item["brand_name"],
                size_ml=int(item["size_ml"]),
            )
            received_cases = int(item.get("received_cases", item["billed_cases"]))
            received_loose = int(item.get("received_loose_bottles", item["billed_loose_bottles"]))
            shortage_bottles = int(item.get("shortage_bottles", 0))
            shortage_status = str(item.get("shortage_status", "none"))
            conn.execute(
                """
                INSERT INTO ksbcl_invoice_items (
                    invoice_id, sku_id, raw_item_name, size_ml, bottles_per_case,
                    billed_cases, billed_loose_bottles,
                    received_cases, received_loose_bottles,
                    shortage_bottles, rate_per_case, line_total, shortage_status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    invoice_id,
                    sku_id,
                    item["raw_item_name"],
                    int(item["size_ml"]),
                    int(item["bottles_per_case"]),
                    int(item["billed_cases"]),
                    int(item["billed_loose_bottles"]),
                    received_cases,
                    received_loose,
                    shortage_bottles,
                    float(item["rate_per_case"]),
                    float(item["line_total"]),
                    shortage_status,
                ),
            )

    return get_staged_invoice_details(conn, invoice_id)


def apply_shortage_patches(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    invoice_id: int,
    patches: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministically apply shortage patches to a staged KSBCL invoice (admin only)."""
    require_admin(session)

    with atomic_transaction(conn):
        inv = conn.execute(
            "SELECT id, status FROM ksbcl_invoices WHERE id = ?;",
            (invoice_id,),
        ).fetchone()
        if inv is None:
            raise ValueError(f"KSBCL invoice id={invoice_id} not found.")
        if inv["status"] != "staged":
            raise InvoiceStateError(
                f"Cannot apply shortage patches to invoice id={invoice_id} in status {inv['status']!r}."
            )

        rows = conn.execute(
            "SELECT * FROM ksbcl_invoice_items WHERE invoice_id = ? ORDER BY id ASC;",
            (invoice_id,),
        ).fetchall()
        items = [dict(r) for r in rows]
        items_by_id = {int(it["id"]): it for it in items}

        for patch in patches:
            target: dict[str, Any] | None = None
            if patch.get("invoice_item_id") is not None:
                item_id = _require_exact_int(patch["invoice_item_id"], "invoice_item_id", minimum=1)
                target = items_by_id.get(item_id)
                if target is None:
                    raise ValueError(
                        f"invoice_item_id={item_id} does not belong to invoice_id={invoice_id}."
                    )
            else:
                brand_query = str(patch.get("brand_query", "")).strip().lower()
                if not brand_query:
                    raise ValueError("Patch must specify either 'invoice_item_id' or 'brand_query'.")
                size_filter = patch.get("size_ml")
                if size_filter is not None:
                    size_filter = _require_exact_int(size_filter, "size_ml", minimum=1)

                matches: list[dict[str, Any]] = []
                for it in items:
                    norm_brand = normalize_ksbcl_item_name(it["raw_item_name"])["brand_name"].lower()
                    raw_lower = str(it["raw_item_name"]).lower()
                    if brand_query in raw_lower or brand_query in norm_brand:
                        if size_filter is None or int(it["size_ml"]) == size_filter:
                            matches.append(it)
                if len(matches) == 0:
                    raise ValueError(
                        f"No invoice item matched brand_query={brand_query!r}, size_ml={size_filter!r}."
                    )
                if len(matches) > 1:
                    raise ValueError(
                        f"Ambiguous patch: {len(matches)} items matched brand_query={brand_query!r}, size_ml={size_filter!r}."
                    )
                target = matches[0]

            missing_cases = _require_exact_int(patch.get("missing_cases", 0), "missing_cases", minimum=0)
            missing_loose = _require_exact_int(
                patch.get("missing_loose_bottles", 0), "missing_loose_bottles", minimum=0
            )
            shortage_status = str(patch.get("shortage_status", "pending_delivery")).strip()
            if shortage_status not in ("pending_delivery", "written_off"):
                raise ValueError(
                    f"Invalid shortage_status {shortage_status!r}; must be 'pending_delivery' or 'written_off'."
                )

            bpc = int(target["bottles_per_case"])
            total_billed = int(target["billed_cases"]) * bpc + int(target["billed_loose_bottles"])
            total_missing = (missing_cases * bpc) + missing_loose

            if not (0 <= total_missing <= total_billed):
                raise ValueError(
                    f"Total missing ({total_missing} btls) exceeds total billed ({total_billed} btls) "
                    f"for item {target['raw_item_name']!r}."
                )

            total_received = total_billed - total_missing
            received_cases = total_received // bpc
            received_loose = total_received % bpc
            effective_status = "none" if total_missing == 0 else shortage_status

            conn.execute(
                """
                UPDATE ksbcl_invoice_items
                SET received_cases = ?,
                    received_loose_bottles = ?,
                    shortage_bottles = ?,
                    shortage_status = ?
                WHERE id = ?;
                """,
                (received_cases, received_loose, total_missing, effective_status, int(target["id"])),
            )
            target["received_cases"] = received_cases
            target["received_loose_bottles"] = received_loose
            target["shortage_bottles"] = total_missing
            target["shortage_status"] = effective_status

    return get_staged_invoice_details(conn, invoice_id)


def commit_staged_invoice(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    invoice_id: int,
    auto_create_missing_skus: bool = True,
) -> dict[str, Any]:
    """Commit a staged KSBCL invoice atomically, updating sealed stock, audit log, and ledger."""
    admin = require_admin(session)
    now = utc_now_iso()

    with atomic_transaction(conn):
        inv = conn.execute(
            "SELECT * FROM ksbcl_invoices WHERE id = ?;",
            (invoice_id,),
        ).fetchone()
        if inv is None:
            raise ValueError(f"KSBCL invoice id={invoice_id} not found.")
        if inv["status"] != "staged":
            raise InvoiceStateError(
                f"Invoice id={invoice_id} ({inv['invoice_no']}) is in status {inv['status']!r}, not 'staged'."
            )

        item_rows = conn.execute(
            "SELECT * FROM ksbcl_invoice_items WHERE invoice_id = ? ORDER BY id ASC;",
            (invoice_id,),
        ).fetchall()
        if not item_rows:
            raise InvoiceStateError(f"Invoice id={invoice_id} has no line items to commit.")

        created_skus: list[int] = []
        committed_items: list[dict[str, Any]] = []

        for item in item_rows:
            sku_id = item["sku_id"]
            if sku_id is None:
                norm = normalize_ksbcl_item_name(item["raw_item_name"])
                # Re-check existing SKU in case another line in this invoice just created it
                sku_id = _match_sku_id(
                    conn,
                    ksbcl_code=norm["ksbcl_code"],
                    brand_name=norm["brand_name"],
                    size_ml=int(item["size_ml"]),
                )
                if sku_id is None:
                    if not auto_create_missing_skus:
                        raise ValueError(
                            f"Unmapped SKU on invoice item id={item['id']} ({item['raw_item_name']!r})."
                        )
                    sku_id = add_sku(
                        conn,
                        admin,
                        brand_name=norm["brand_name"],
                        size_ml=int(item["size_ml"]),
                        category=infer_category(norm["brand_name"]),
                        bottles_per_case=int(item["bottles_per_case"]),
                        ksbcl_code=norm["ksbcl_code"],
                    )
                    created_skus.append(sku_id)

                conn.execute(
                    "UPDATE ksbcl_invoice_items SET sku_id = ? WHERE id = ?;",
                    (sku_id, int(item["id"])),
                )

            sku_row = conn.execute(
                "SELECT id, sealed_bottles, open_ml, bottles_per_case FROM skus WHERE id = ?;",
                (sku_id,),
            ).fetchone()
            bpc = int(item["bottles_per_case"])
            received_total = int(item["received_cases"]) * bpc + int(item["received_loose_bottles"])

            current_sealed = int(sku_row["sealed_bottles"])
            current_open_ml = int(sku_row["open_ml"])
            new_sealed = current_sealed + received_total

            if received_total > 0:
                conn.execute(
                    "UPDATE skus SET sealed_bottles = ? WHERE id = ?;",
                    (new_sealed, sku_id),
                )
                conn.execute(
                    """
                    INSERT INTO stock_audit_log (
                        logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
                        sealed_after, open_ml_after, actor_id, note
                    )
                    VALUES (?, ?, 'ksbcl_stock_in', ?, 0, ?, ?, ?, ?);
                    """,
                    (
                        now,
                        sku_id,
                        received_total,
                        new_sealed,
                        current_open_ml,
                        admin.user_id,
                        (
                            f"KSBCL Invoice {inv['invoice_no']}: received "
                            f"{item['received_cases']}c + {item['received_loose_bottles']}b "
                            f"(shortage: {item['shortage_bottles']}b)"
                        ),
                    ),
                )

            sku_bpc = int(sku_row["bottles_per_case"])
            committed_items.append(
                {
                    "invoice_item_id": int(item["id"]),
                    "sku_id": int(sku_id),
                    "received_bottles": received_total,
                    "shortage_bottles": int(item["shortage_bottles"]),
                    "shortage_status": str(item["shortage_status"]),
                    "cases_after": new_sealed // sku_bpc,
                    "loose_bottles_after": new_sealed % sku_bpc,
                    "total_sealed_after": new_sealed,
                    "open_ml_after": current_open_ml,
                }
            )

        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_date, entry_type, category, payment_mode,
                amount, description, reference_id, created_by
            )
            VALUES (?, 'debit', 'ksbcl_purchase', 'bank', ?, ?, ?, ?);
            """,
            (
                now,
                float(inv["total_amount"]),
                f"KSBCL Invoice {inv['invoice_no']} (Permit: {inv['permit_no'] or 'N/A'})",
                str(inv["invoice_no"]),
                admin.user_id,
            ),
        )

        conn.execute(
            "UPDATE ksbcl_invoices SET status = 'committed', committed_at = ? WHERE id = ?;",
            (now, invoice_id),
        )

    return {
        "invoice_id": invoice_id,
        "invoice_no": str(inv["invoice_no"]),
        "status": "committed",
        "committed_at": now,
        "total_amount": float(inv["total_amount"]),
        "created_skus": created_skus,
        "items": committed_items,
    }


def resolve_shortage(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    invoice_item_id: int,
    arrived_cases: int = 0,
    arrived_loose: int = 0,
) -> dict[str, Any]:
    """Resolve a pending KSBCL shortage atomically when delayed stock arrives (admin only)."""
    admin = require_admin(session)
    _require_exact_int(arrived_cases, "arrived_cases", minimum=0)
    _require_exact_int(arrived_loose, "arrived_loose", minimum=0)
    if arrived_cases == 0 and arrived_loose == 0:
        raise ValueError("Must specify at least 1 arrived case or loose bottle.")

    now = utc_now_iso()
    with atomic_transaction(conn):
        row = conn.execute(
            """
            SELECT i.*, inv.invoice_no, inv.status AS invoice_status
            FROM ksbcl_invoice_items i
            JOIN ksbcl_invoices inv ON inv.id = i.invoice_id
            WHERE i.id = ?;
            """,
            (invoice_item_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Invoice item id={invoice_item_id} not found.")
        if row["invoice_status"] != "committed":
            raise InvoiceStateError(
                f"Cannot resolve shortage before invoice {row['invoice_no']!r} is committed."
            )
        if row["sku_id"] is None:
            raise InvoiceStateError(f"Invoice item id={invoice_item_id} has no linked SKU.")
        if row["shortage_status"] != "pending_delivery" or int(row["shortage_bottles"]) <= 0:
            raise InvoiceStateError(
                f"Invoice item id={invoice_item_id} has no pending delivery shortage."
            )

        bpc = int(row["bottles_per_case"])
        arrived_total = (arrived_cases * bpc) + arrived_loose
        current_shortage = int(row["shortage_bottles"])
        if arrived_total > current_shortage:
            raise ValueError(
                f"Arrived quantity ({arrived_total} btls) exceeds pending shortage ({current_shortage} btls)."
            )

        prev_received_total = int(row["received_cases"]) * bpc + int(row["received_loose_bottles"])
        new_received_total = prev_received_total + arrived_total
        new_received_cases = new_received_total // bpc
        new_received_loose = new_received_total % bpc
        new_shortage = current_shortage - arrived_total
        new_status = "resolved" if new_shortage == 0 else "pending_delivery"

        conn.execute(
            """
            UPDATE ksbcl_invoice_items
            SET received_cases = ?,
                received_loose_bottles = ?,
                shortage_bottles = ?,
                shortage_status = ?
            WHERE id = ?;
            """,
            (new_received_cases, new_received_loose, new_shortage, new_status, invoice_item_id),
        )

        sku_id = int(row["sku_id"])
        sku = conn.execute(
            "SELECT sealed_bottles, open_ml, bottles_per_case FROM skus WHERE id = ?;",
            (sku_id,),
        ).fetchone()
        sku_bpc = int(sku["bottles_per_case"])
        new_sealed = int(sku["sealed_bottles"]) + arrived_total
        current_open_ml = int(sku["open_ml"])

        conn.execute(
            "UPDATE skus SET sealed_bottles = ? WHERE id = ?;",
            (new_sealed, sku_id),
        )
        conn.execute(
            """
            INSERT INTO stock_audit_log (
                logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
                sealed_after, open_ml_after, actor_id, note
            )
            VALUES (?, ?, 'shortage_resolved', ?, 0, ?, ?, ?, ?);
            """,
            (
                now,
                sku_id,
                arrived_total,
                new_sealed,
                current_open_ml,
                admin.user_id,
                (
                    f"Shortage resolved for KSBCL Invoice {row['invoice_no']}: "
                    f"+{arrived_cases}c +{arrived_loose}b (remaining shortage: {new_shortage}b)"
                ),
            ),
        )

    return {
        "invoice_item_id": invoice_item_id,
        "sku_id": sku_id,
        "arrived_bottles": arrived_total,
        "remaining_shortage_bottles": new_shortage,
        "shortage_status": new_status,
        "cases": new_sealed // sku_bpc,
        "loose_bottles": new_sealed % sku_bpc,
        "total_sealed_bottles": new_sealed,
        "open_ml": current_open_ml,
    }
