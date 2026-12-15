"""Read-only SQL guard, offline BarCopilot (LLM + fallback), and NL shortage patcher."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from core.ksbcl_parser import normalize_ksbcl_item_name
from core.local_ai import LlamaServerManager, LocalAIUnavailableError
from core.paths import get_db_path


class UnsafeSQLError(ValueError):
    """Raised when a SQL query violates the strict read-only SELECT/WITH security policy."""


_DANGEROUS_KEYWORDS = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "REPLACE",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "VACUUM",
    "REINDEX",
    "TRIGGER",
    "TRANSACTION",
    "COMMIT",
    "ROLLBACK",
)
_DANGEROUS_RE = re.compile(
    r"\b(?:" + "|".join(_DANGEROUS_KEYWORDS) + r")\b",
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"^```(?:sql|json)?\s*\n?(.*?)\n?```$", re.IGNORECASE | re.DOTALL)

# Compact schema prompt (<450 tokens) tailored for 2048-token context on 4 GB RAM hardware.
SCHEMA_PROMPT = """SQLite read-only schema for Yellappa Bar:
Views:
- v_sku_stock_summary(sku_id, ksbcl_code, barcode, category, brand_name, size_ml, bottles_per_case, sealed_bottles, sealed_cases, loose_bottles, open_ml, tagged_open_bottles, tagged_open_ml, total_available_ml, is_active)
- v_daily_sales_summary(sale_date, transaction_count, total_units_sold, total_ml_sold, total_revenue, cash_revenue, upi_revenue, card_revenue, credit_revenue)
- v_hourly_sales_heatmap(day_of_week, hour_of_day, transaction_count, total_units_sold, total_ml_sold, total_revenue)
- v_monthly_brand_sales(sale_month, sku_id, brand_name, category, size_ml, transaction_count, total_units_sold, total_ml_sold, total_revenue)
Tables:
- sales(id, bill_no, sold_at, sku_id, tag_code, pour_ml, quantity, unit_price, total_amount, payment_mode, customer_name, cashier_id)
- skus(id, ksbcl_code, barcode, category, brand_name, size_ml, bottles_per_case, sealed_bottles, open_ml, is_active)
- ledger_entries(id, entry_date, entry_type, category, payment_mode, amount, description, reference_id)
- consumables(id, name, unit, current_qty, unit_price, updated_at)
- ksbcl_invoices(id, invoice_no, invoice_date, permit_no, total_amount, tcs_amount, status, committed_at)
- ksbcl_invoice_items(id, invoice_id, sku_id, raw_item_name, size_ml, bottles_per_case, billed_cases, billed_loose_bottles, received_cases, received_loose_bottles, shortage_bottles, rate_per_case, line_total, shortage_status)"""


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    match = _CODE_FENCE_RE.match(cleaned)
    if match:
        return match.group(1).strip()
    # Handle fences embedded inside extra prose
    embedded = re.search(r"```(?:sql|json)?\s*\n?(.*?)\n?```", cleaned, re.IGNORECASE | re.DOTALL)
    if embedded:
        return embedded.group(1).strip()
    return cleaned


def validate_read_only_sql(sql: str) -> str:
    """Validate and sanitize a read-only SQLite ``SELECT``/``WITH`` query."""
    if not isinstance(sql, str):
        raise UnsafeSQLError("SQL query must be a string.")

    cleaned = _strip_code_fences(sql).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()

    if not cleaned:
        raise UnsafeSQLError("SQL query is empty.")

    if "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise UnsafeSQLError("SQL comments ('--', '/*', '*/') are strictly forbidden.")

    if ";" in cleaned:
        raise UnsafeSQLError("Stacked SQL statements (embedded semicolons) are strictly forbidden.")

    if not re.match(r"^(?:SELECT|WITH)\b", cleaned, re.IGNORECASE):
        raise UnsafeSQLError("Only read-only SELECT or WITH queries are permitted.")

    danger = _DANGEROUS_RE.search(cleaned)
    if danger:
        raise UnsafeSQLError(f"Forbidden SQL keyword detected: {danger.group(0).upper()}.")

    return cleaned


def execute_read_only_sql(
    db_path: Path | str,
    sql: str,
    max_rows: int = 100,
) -> dict[str, Any]:
    """Execute a validated query on a dedicated OS-level read-only SQLite URI connection."""
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError("max_rows must be an integer >= 1.")

    cleaned_sql = validate_read_only_sql(sql)
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Database file not found: {resolved}")

    uri_path = resolved.as_posix().replace("?", "%3f").replace("#", "%23")
    ro_uri = f"file:{uri_path}?mode=ro"

    with closing(sqlite3.connect(ro_uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        cursor = conn.execute(cleaned_sql)
        columns = [desc[0] for desc in (cursor.description or [])]
        fetched = cursor.fetchmany(max_rows)
        rows = [{col: row[col] for col in columns} for row in fetched]

    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "sql": cleaned_sql,
    }


def _fmt_hour_label(hour: int) -> str:
    h = int(hour) % 24
    suffix = "AM" if h < 12 else "PM"
    display = 12 if h % 12 == 0 else h % 12
    return f"{display}:00 {suffix} ({h:02d}:00)"


def _extract_recommendations_from_text(text: str) -> list[str]:
    recs: list[str] = []
    lines = text.splitlines()
    in_rec_section = False
    for line in lines:
        stripped = line.strip()
        lower = stripped.lower()
        if "recommendation" in lower or "action item" in lower or "suggestion" in lower:
            in_rec_section = True
            after_colon = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
            if after_colon:
                recs.append(after_colon.lstrip("-*•0123456789. "))
            continue
        if in_rec_section and stripped:
            bullet = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", stripped)
            if bullet:
                recs.append(bullet)
    return recs[:3]


class BarCopilot:
    """Offline bar-owner analytics assistant using local text-to-SQL with deterministic fallback."""

    def __init__(
        self,
        llm_manager: LlamaServerManager | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        self.llm_manager: LlamaServerManager = llm_manager or LlamaServerManager()
        self.default_db_path: Path | None = Path(db_path) if db_path is not None else None

    def _ask_with_llm(self, question: str, db_path: Path) -> dict[str, Any]:
        sql_messages = [
            {
                "role": "system",
                "content": (
                    "You are a SQLite analyst for Yellappa Bar. "
                    "Return ONLY one valid read-only SQLite SELECT query with no explanation.\n"
                    "RULES: The 'sales' table does NOT have 'brand_name' (it only has 'sku_id'). "
                    "Always query v_monthly_brand_sales for brand sales/revenue, "
                    "v_hourly_sales_heatmap for peak hours, and v_sku_stock_summary for current stock/cases/liters.\n"
                    "Examples:\n"
                    "- highest sales brand -> SELECT brand_name, ROUND(SUM(total_revenue), 2) AS total_revenue FROM v_monthly_brand_sales GROUP BY brand_name ORDER BY total_revenue DESC LIMIT 5\n"
                    "- peak rush hour -> SELECT hour_of_day, ROUND(SUM(total_revenue), 2) AS total_revenue FROM v_hourly_sales_heatmap GROUP BY hour_of_day ORDER BY total_revenue DESC LIMIT 5\n"
                    "- low stock -> SELECT brand_name, sealed_cases, loose_bottles, total_available_ml FROM v_sku_stock_summary WHERE is_active = 1 ORDER BY sealed_bottles ASC LIMIT 10\n"
                    f"{SCHEMA_PROMPT}"
                ),
            },
            {"role": "user", "content": question},
        ]

        raw_sql = self.llm_manager.chat_completion(
            sql_messages,
            temperature=0.0,
            max_tokens=256,
            json_mode=False,
        )

        try:
            data = execute_read_only_sql(db_path, raw_sql)
        except sqlite3.Error as first_err:
            # Allow at most 1 self-correction retry with the exact SQLite error
            retry_messages = [
                *sql_messages,
                {"role": "assistant", "content": raw_sql},
                {
                    "role": "user",
                    "content": (
                        f"That SQLite query failed with error: {first_err}\n"
                        "Return ONLY a corrected single read-only SELECT query."
                    ),
                },
            ]
            corrected_sql = self.llm_manager.chat_completion(
                retry_messages,
                temperature=0.0,
                max_tokens=256,
                json_mode=False,
            )
            data = execute_read_only_sql(db_path, corrected_sql)

        rows_json = json.dumps(data["rows"][:25], ensure_ascii=False)
        answer_messages = [
            {
                "role": "system",
                "content": (
                    "You are the offline assistant for Yellappa Bar. "
                    "Answer concisely in plain English using ONLY the exact numbers from the SQL result. "
                    "Never invent figures. End with 'Recommendations:' followed by 1-2 short bullet points."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Owner question: {question}\n"
                    f"Executed SQL: {data['sql']}\n"
                    f"Result rows ({data['row_count']} total): {rows_json}"
                ),
            },
        ]
        answer_text = self.llm_manager.chat_completion(
            answer_messages,
            temperature=0.2,
            max_tokens=512,
            json_mode=False,
        )
        recommendations = _extract_recommendations_from_text(answer_text)
        return {
            "answer": answer_text,
            "sql": data["sql"],
            "data": data,
            "mode": "llm",
            "recommendations": recommendations,
        }

    def _ask_fallback(self, question: str, db_path: Path) -> dict[str, Any]:
        q = question.lower()
        recommendations: list[str] = []

        if any(k in q for k in ("water", "soda", "ice", "consumable", "mineral")):
            sql = (
                "SELECT name, unit, current_qty, unit_price "
                "FROM consumables ORDER BY name ASC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No consumables (water, soda, ice) are currently recorded in the database."
            else:
                parts = [
                    f"{r['name']}: {r['current_qty']} {r['unit']} remaining (₹{float(r['unit_price']):,.2f}/{r['unit']})"
                    for r in data["rows"]
                ]
                answer = "Current consumables balance — " + "; ".join(parts) + "."
                low_items = [r["name"] for r in data["rows"] if int(r["current_qty"]) < 20]
                if low_items:
                    recommendations.append(f"Restock low consumables soon: {', '.join(low_items)}.")
                else:
                    recommendations.append("Consumable stock levels are healthy; review again at week-end.")

        elif any(k in q for k in ("shortage", "pending delivery", "missing", "didn't arrive", "undelivered")):
            sql = (
                "SELECT inv.invoice_no, inv.invoice_date, COALESCE(s.brand_name, i.raw_item_name) AS brand_name, "
                "i.size_ml, i.shortage_bottles, i.shortage_status "
                "FROM ksbcl_invoice_items i "
                "JOIN ksbcl_invoices inv ON inv.id = i.invoice_id "
                "LEFT JOIN skus s ON s.id = i.sku_id "
                "WHERE i.shortage_status = 'pending_delivery' AND i.shortage_bottles > 0 "
                "ORDER BY inv.invoice_date ASC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "There are currently no pending KSBCL delivery shortages."
            else:
                parts = [
                    f"{r['brand_name']} ({r['size_ml']}ml): {r['shortage_bottles']} btls pending from {r['invoice_no']}"
                    for r in data["rows"]
                ]
                answer = "Pending KSBCL shortages — " + "; ".join(parts) + "."
                recommendations.append("Follow up with KSBCL depot for pending shortage deliveries before next indent.")

        elif any(k in q for k in ("hour", "rush", "peak", "busiest", "busy", "time")):
            sql = (
                "SELECT hour_of_day, SUM(transaction_count) AS transactions, "
                "SUM(total_units_sold) AS units_sold, SUM(total_ml_sold) AS total_ml, "
                "ROUND(SUM(total_revenue), 2) AS total_revenue "
                "FROM v_hourly_sales_heatmap "
                "GROUP BY hour_of_day "
                "ORDER BY total_revenue DESC, transactions DESC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No hourly sales data is available yet."
            else:
                top = data["rows"][0]
                peak_label = _fmt_hour_label(int(top["hour_of_day"]))
                answer = (
                    f"Peak sales hour is {peak_label} with ₹{float(top['total_revenue']):,.2f} "
                    f"in revenue across {top['transactions']} transactions ({top['total_ml']} ml sold)."
                )
                recommendations.append(
                    f"Pre-chill fast-moving beer and keep extra staff at the counter before {peak_label}."
                )

        elif any(k in q for k in ("slow", "lowest", "least", "worst", "dead stock")):
            sql = (
                "SELECT s.brand_name, s.category, s.size_ml, s.sealed_cases, s.loose_bottles, "
                "COALESCE(ROUND(SUM(sa.total_amount), 2), 0) AS total_revenue "
                "FROM v_sku_stock_summary s "
                "LEFT JOIN sales sa ON sa.sku_id = s.sku_id "
                "WHERE s.is_active = 1 "
                "GROUP BY s.sku_id, s.brand_name, s.category, s.size_ml, s.sealed_cases, s.loose_bottles "
                "ORDER BY total_revenue ASC, s.sealed_bottles DESC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No active SKUs found."
            else:
                slow = data["rows"][0]
                answer = (
                    f"Slowest-moving SKU is {slow['brand_name']} ({slow['size_ml']}ml) with "
                    f"₹{float(slow['total_revenue']):,.2f} in sales and "
                    f"{slow['sealed_cases']} cases, {slow['loose_bottles']} loose bottles in stock."
                )
                recommendations.append(
                    f"Pause reordering {slow['brand_name']} ({slow['size_ml']}ml) until existing stock clears."
                )

        elif any(k in q for k in ("low stock", "reorder", "out of stock", "running low", "inventory", "stock")):
            sql = (
                "SELECT brand_name, category, size_ml, sealed_cases, loose_bottles, sealed_bottles, open_ml "
                "FROM v_sku_stock_summary "
                "WHERE is_active = 1 "
                "ORDER BY sealed_bottles ASC, brand_name ASC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No active liquor stock is currently recorded."
            else:
                low = [r for r in data["rows"] if int(r["sealed_cases"]) < 2]
                preview = (low or data["rows"])[:5]
                parts = [
                    f"{r['brand_name']} ({r['size_ml']}ml): {r['sealed_cases']}c {r['loose_bottles']}b + {r['open_ml']}ml open"
                    for r in preview
                ]
                answer = "Current lowest stock items — " + "; ".join(parts) + "."
                if low:
                    recommendations.append(
                        f"Add {low[0]['brand_name']} ({low[0]['size_ml']}ml) to the next KSBCL purchase order."
                    )

        elif any(k in q for k in ("brand", "top", "highest", "best", "popular", "most sold")):
            sql = (
                "SELECT brand_name, category, size_ml, SUM(transaction_count) AS transactions, "
                "SUM(total_units_sold) AS units_sold, SUM(total_ml_sold) AS total_ml, "
                "ROUND(SUM(total_revenue), 2) AS total_revenue "
                "FROM v_monthly_brand_sales "
                "GROUP BY sku_id, brand_name, category, size_ml "
                "ORDER BY total_revenue DESC, total_ml DESC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No brand sales have been recorded yet."
            else:
                top = data["rows"][0]
                answer = (
                    f"Highest-selling brand is {top['brand_name']} ({top['size_ml']}ml) with "
                    f"₹{float(top['total_revenue']):,.2f} in revenue ({top['total_ml']} ml sold across "
                    f"{top['transactions']} transactions)."
                )
                recommendations.append(
                    f"Maintain at least 2 weeks of buffer stock for top seller {top['brand_name']} ({top['size_ml']}ml)."
                )

        elif any(k in q for k in ("upi", "cash", "card", "payment", "mode")):
            sql = (
                "SELECT payment_mode, COUNT(*) AS transactions, "
                "ROUND(SUM(total_amount), 2) AS total_revenue "
                "FROM sales GROUP BY payment_mode ORDER BY total_revenue DESC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No sales transactions recorded yet."
            else:
                parts = [
                    f"{str(r['payment_mode']).upper()}: ₹{float(r['total_revenue']):,.2f} ({r['transactions']} txns)"
                    for r in data["rows"]
                ]
                answer = "Sales by payment mode — " + "; ".join(parts) + "."
                recommendations.append("Reconcile daily cash drawer and UPI settlement reports before closing.")

        elif any(k in q for k in ("debit", "credit", "balance", "expense", "ledger", "profit", "net")):
            sql = (
                "SELECT entry_type, category, ROUND(SUM(amount), 2) AS total_amount "
                "FROM ledger_entries GROUP BY entry_type, category "
                "ORDER BY entry_type ASC, total_amount DESC"
            )
            data = execute_read_only_sql(db_path, sql)
            credits = sum(float(r["total_amount"]) for r in data["rows"] if r["entry_type"] == "credit")
            debits = sum(float(r["total_amount"]) for r in data["rows"] if r["entry_type"] == "debit")
            net = round(credits - debits, 2)
            answer = (
                f"Ledger totals — Credits: ₹{credits:,.2f}, Debits: ₹{debits:,.2f}, "
                f"Net Balance: {'-' if net < 0 else ''}₹{abs(net):,.2f}."
            )
            recommendations.append("Review operating expense categories monthly to protect bar margins.")

        else:
            sql = (
                "SELECT sale_date, transaction_count, total_units_sold, total_ml_sold, "
                "total_revenue, cash_revenue, upi_revenue, card_revenue, credit_revenue "
                "FROM v_daily_sales_summary ORDER BY sale_date DESC"
            )
            data = execute_read_only_sql(db_path, sql)
            if not data["rows"]:
                answer = "No sales have been recorded yet."
            else:
                total_rev = sum(float(r["total_revenue"]) for r in data["rows"])
                total_txns = sum(int(r["transaction_count"]) for r in data["rows"])
                answer = (
                    f"Recorded sales across {len(data['rows'])} day(s): "
                    f"₹{total_rev:,.2f} total revenue over {total_txns} transactions."
                )
                recommendations.append("Track daily peak hours and top brands to optimize KSBCL ordering.")

        return {
            "answer": answer,
            "sql": data["sql"],
            "data": data,
            "mode": "fallback",
            "recommendations": recommendations,
        }

    def ask(self, question: str, db_path: Path | str | None = None) -> dict[str, Any]:
        """Answer a bar-owner question using local LLM text-to-SQL with deterministic fallback."""
        cleaned_question = (question or "").strip()
        if not cleaned_question:
            raise ValueError("Question must be a non-empty string.")

        resolved_db = (
            Path(db_path)
            if db_path is not None
            else (self.default_db_path if self.default_db_path is not None else get_db_path())
        )

        try:
            return self._ask_with_llm(cleaned_question, resolved_db)
        except (LocalAIUnavailableError, sqlite3.Error, UnsafeSQLError):
            return self._ask_fallback(cleaned_question, resolved_db)


# ---------------------------------------------------------------------------
# Natural-Language KSBCL Shortage Patcher (LLM + Deterministic Regex Fallback)
# ---------------------------------------------------------------------------

_BREAKAGE_WORDS_RE = re.compile(
    r"\b(?:broke|broken|breakage|damage|damaged|leak|leaked|leaking|shatter|shattered|crack|cracked|spoil|spoiled|written[\s_-]*off|write[\s_-]*off)\b",
    re.IGNORECASE,
)
_CASES_RE = re.compile(r"(\d+)\s*(?:cases?|cbs?|boxes?)\b", re.IGNORECASE)
_BOTTLES_RE = re.compile(r"(\d+)\s*(?:loose\s+)?(?:bottles?|btls?|pcs?|pieces?)\b", re.IGNORECASE)
_SIZE_CLAUSE_RE = re.compile(r"(\d{2,4})\s*ml\b", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"(?:\s+(?:and|also|plus)\s+|[,;\n]+)", re.IGNORECASE)
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "of", "in", "on", "for", "from", "to", "was", "were", "is", "are",
        "did", "didn", "didnt", "not", "come", "came", "arrive", "arrived", "missing", "short",
        "shortage", "pending", "delivery", "broke", "broken", "damaged", "damage", "leaked",
        "case", "cases", "cb", "cbs", "bottle", "bottles", "btl", "btls", "loose", "ml",
    }
)


def _validate_and_normalize_patches(
    raw_patches: list[dict[str, Any]],
    staged_items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    items_by_id = {int(item["id"]): item for item in staged_items if "id" in item}
    merged: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []

    for idx, raw in enumerate(raw_patches):
        if not isinstance(raw, dict):
            warnings.append(f"Ignored non-object patch at index {idx}.")
            continue

        item_id_val = raw.get("invoice_item_id")
        if isinstance(item_id_val, bool) or not isinstance(item_id_val, int):
            warnings.append(f"Ignored patch at index {idx}: invalid invoice_item_id {item_id_val!r}.")
            continue
        item = items_by_id.get(item_id_val)
        if item is None:
            warnings.append(f"Ignored patch for unknown invoice_item_id={item_id_val}.")
            continue

        missing_cases = raw.get("missing_cases", 0)
        missing_loose = raw.get("missing_loose_bottles", 0)
        if (
            isinstance(missing_cases, bool)
            or not isinstance(missing_cases, int)
            or missing_cases < 0
            or isinstance(missing_loose, bool)
            or not isinstance(missing_loose, int)
            or missing_loose < 0
        ):
            warnings.append(f"Ignored patch for item {item_id_val}: negative or non-integer quantities.")
            continue

        bpc = int(item["bottles_per_case"])
        billed_total = int(item["billed_cases"]) * bpc + int(item["billed_loose_bottles"])
        missing_total = (missing_cases * bpc) + missing_loose
        if missing_total <= 0:
            warnings.append(f"Ignored zero-quantity patch for item {item_id_val}.")
            continue
        if missing_total > billed_total:
            warnings.append(
                f"Ignored patch for {item['raw_item_name']!r}: missing {missing_total} btls exceeds billed {billed_total} btls."
            )
            continue

        status = str(raw.get("shortage_status", "pending_delivery")).strip()
        if status not in ("pending_delivery", "written_off"):
            status = "pending_delivery"

        if item_id_val in merged:
            prev = merged[item_id_val]
            combined_total = (
                (prev["missing_cases"] * bpc + prev["missing_loose_bottles"]) + missing_total
            )
            if combined_total > billed_total:
                warnings.append(
                    f"Ignored duplicate patch for {item['raw_item_name']!r}: combined shortage exceeds billed."
                )
                continue
            prev["missing_cases"] = combined_total // bpc
            prev["missing_loose_bottles"] = combined_total % bpc
            if status == "written_off":
                prev["shortage_status"] = "written_off"
        else:
            merged[item_id_val] = {
                "invoice_item_id": item_id_val,
                "missing_cases": missing_cases,
                "missing_loose_bottles": missing_loose,
                "shortage_status": status,
            }

    return list(merged.values()), warnings


def _tokenize_brand(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return {tok for tok in cleaned.split() if len(tok) >= 2 and tok not in _STOPWORDS and not tok.isdigit()}


def _parse_shortage_fallback(
    instruction: str,
    staged_items: list[dict[str, Any]],
) -> dict[str, Any]:
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(instruction) if c.strip()]
    raw_patches: list[dict[str, Any]] = []
    warnings: list[str] = []

    for clause in clauses:
        cases_match = _CASES_RE.search(clause)
        bottles_match = _BOTTLES_RE.search(clause)
        missing_cases = int(cases_match.group(1)) if cases_match else 0
        missing_loose = int(bottles_match.group(1)) if bottles_match else 0

        if missing_cases == 0 and missing_loose == 0:
            continue

        size_match = _SIZE_CLAUSE_RE.search(clause)
        clause_size = int(size_match.group(1)) if size_match else None
        status = "written_off" if _BREAKAGE_WORDS_RE.search(clause) else "pending_delivery"

        clause_tokens = _tokenize_brand(clause)
        best_item: dict[str, Any] | None = None
        best_score = 0

        for item in staged_items:
            raw_name = str(item.get("raw_item_name", ""))
            norm_brand = normalize_ksbcl_item_name(raw_name)["brand_name"]
            item_tokens = _tokenize_brand(norm_brand) | _tokenize_brand(raw_name)
            overlap = len(clause_tokens & item_tokens)
            if overlap == 0:
                continue

            score = overlap * 10
            if clause_size is not None:
                if int(item["size_ml"]) == clause_size:
                    score += 15
                else:
                    score -= 10

            if score > best_score:
                best_score = score
                best_item = item

        if best_item is None:
            warnings.append(f"Could not match staged invoice item for clause: {clause!r}.")
            continue

        raw_patches.append(
            {
                "invoice_item_id": int(best_item["id"]),
                "missing_cases": missing_cases,
                "missing_loose_bottles": missing_loose,
                "shortage_status": status,
            }
        )

    valid_patches, val_warnings = _validate_and_normalize_patches(raw_patches, staged_items)
    return {
        "patches": valid_patches,
        "mode": "fallback",
        "warnings": warnings + val_warnings,
    }


def parse_shortage_instruction(
    instruction: str,
    staged_items: list[dict[str, Any]],
    llm_manager: LlamaServerManager | None = None,
) -> dict[str, Any]:
    """Convert an owner's plain-English shortage note into validated Phase 2 shortage patches."""
    cleaned_instruction = (instruction or "").strip()
    if not cleaned_instruction:
        return {"patches": [], "mode": "fallback", "warnings": ["Empty shortage instruction."]}
    if not staged_items:
        return {"patches": [], "mode": "fallback", "warnings": ["No staged invoice items provided."]}

    if llm_manager is not None:
        compact_items = [
            {
                "invoice_item_id": int(it["id"]),
                "raw_item_name": it["raw_item_name"],
                "size_ml": int(it["size_ml"]),
                "bottles_per_case": int(it["bottles_per_case"]),
                "billed_cases": int(it["billed_cases"]),
                "billed_loose_bottles": int(it["billed_loose_bottles"]),
            }
            for it in staged_items
        ]
        messages = [
            {
                "role": "system",
                "content": (
                    "Convert the bar owner's delivery shortage note into strict JSON.\n"
                    'Output schema: {"patches": [{"invoice_item_id": int, "missing_cases": int, '
                    '"missing_loose_bottles": int, "shortage_status": "pending_delivery" | "written_off"}]}.\n'
                    "Rules: Use 'written_off' for broken/damaged/leaked bottles; "
                    "use 'pending_delivery' for missing/undelivered items. "
                    "Only use invoice_item_id values from the provided staged items list. Return JSON only."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Staged items: {json.dumps(compact_items, ensure_ascii=False)}\n"
                    f"Owner note: {cleaned_instruction}"
                ),
            },
        ]
        try:
            raw_response = llm_manager.chat_completion(
                messages,
                temperature=0.0,
                max_tokens=384,
                json_mode=True,
            )
            cleaned_json = _strip_code_fences(raw_response)
            parsed = json.loads(cleaned_json)
            if isinstance(parsed, dict) and isinstance(parsed.get("patches"), list):
                valid_patches, warnings = _validate_and_normalize_patches(
                    parsed["patches"], staged_items
                )
                return {
                    "patches": valid_patches,
                    "mode": "llm",
                    "warnings": warnings,
                }
        except (LocalAIUnavailableError, ValueError, TypeError):
            pass

    return _parse_shortage_fallback(cleaned_instruction, staged_items)
