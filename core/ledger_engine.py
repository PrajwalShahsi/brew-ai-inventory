"""Deterministic financial ledger, consumables tracking, and monthly reconciliation engine."""

from __future__ import annotations

import calendar
import sqlite3
from typing import Any

from core.auth import AuthSession, require_admin, require_authenticated
from core.db import atomic_transaction, utc_now_iso
from core.ksbcl_parser import get_pending_shortages

VALID_ENTRY_TYPES = frozenset({"credit", "debit"})


def _require_exact_int(value: Any, field_name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an exact integer, got {type(value).__name__}.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {value}.")
    return value


def _require_number(value: Any, field_name: str, *, strictly_positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a number, got {type(value).__name__}.")
    numeric = float(value)
    if strictly_positive and numeric <= 0:
        raise ValueError(f"{field_name} must be > 0, got {numeric}.")
    if not strictly_positive and numeric < 0:
        raise ValueError(f"{field_name} must be >= 0, got {numeric}.")
    return round(numeric, 2)


def add_ledger_entry(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    entry_type: str,
    category: str,
    amount: float,
    payment_mode: str = "cash",
    description: str = "",
    entry_date: str | None = None,
    reference_id: str | None = None,
) -> int:
    """Record a manual credit or debit entry into ``ledger_entries`` (admin only)."""
    admin = require_admin(session)
    if entry_type not in VALID_ENTRY_TYPES:
        raise ValueError(f"Invalid entry_type {entry_type!r}; must be 'credit' or 'debit'.")
    cleaned_category = (category or "").strip()
    if not cleaned_category:
        raise ValueError("category must be a non-empty string.")
    validated_amount = _require_number(amount, "amount", strictly_positive=True)
    ts = entry_date if entry_date is not None else utc_now_iso()

    with atomic_transaction(conn):
        cursor = conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_date, entry_type, category, payment_mode,
                amount, description, reference_id, created_by
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                ts,
                entry_type,
                cleaned_category,
                (payment_mode or "cash").strip(),
                validated_amount,
                description.strip(),
                reference_id,
                admin.user_id,
            ),
        )
        return int(cursor.lastrowid)


def add_consumable(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    name: str,
    unit: str = "bottles",
    initial_qty: int = 0,
    unit_price: float = 0.0,
) -> int:
    """Create a tracked consumable item such as Mineral Water 1L, Soda, or Ice (admin only)."""
    admin = require_admin(session)
    cleaned_name = (name or "").strip()
    cleaned_unit = (unit or "").strip()
    if not cleaned_name:
        raise ValueError("Consumable name must be non-empty.")
    if not cleaned_unit:
        raise ValueError("Consumable unit must be non-empty.")
    qty = _require_exact_int(initial_qty, "initial_qty", minimum=0)
    price = _require_number(unit_price, "unit_price", strictly_positive=False)
    now = utc_now_iso()

    with atomic_transaction(conn):
        cursor = conn.execute(
            """
            INSERT INTO consumables (name, unit, current_qty, unit_price, updated_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (cleaned_name, cleaned_unit, qty, price, now),
        )
        consumable_id = int(cursor.lastrowid)
        if qty > 0:
            conn.execute(
                """
                INSERT INTO consumable_logs (
                    consumable_id, logged_at, qty_delta, reason, amount, actor_id
                )
                VALUES (?, ?, ?, 'Initial stock', 0.0, ?);
                """,
                (consumable_id, now, qty, admin.user_id),
            )
        return consumable_id


def adjust_consumable(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    consumable_id: int,
    qty_delta: int,
    reason: str,
    amount: float = 0.0,
) -> dict[str, Any]:
    """Adjust consumable quantity atomically, log movement, and record ledger cashflow if priced."""
    actor = require_authenticated(session)
    delta = _require_exact_int(qty_delta, "qty_delta")
    if delta == 0:
        raise ValueError("qty_delta must be non-zero.")
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise ValueError("reason must be non-empty.")
    validated_amount = _require_number(amount, "amount", strictly_positive=False)
    now = utc_now_iso()

    with atomic_transaction(conn):
        row = conn.execute(
            "SELECT id, name, unit, current_qty, unit_price FROM consumables WHERE id = ?;",
            (consumable_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Consumable id={consumable_id} not found.")

        current_qty = int(row["current_qty"])
        new_qty = current_qty + delta
        if new_qty < 0:
            raise ValueError(
                f"Insufficient consumable stock for {row['name']!r}: "
                f"have {current_qty} {row['unit']}, requested change {delta}."
            )

        conn.execute(
            "UPDATE consumables SET current_qty = ?, updated_at = ? WHERE id = ?;",
            (new_qty, now, consumable_id),
        )
        log_cursor = conn.execute(
            """
            INSERT INTO consumable_logs (
                consumable_id, logged_at, qty_delta, reason, amount, actor_id
            )
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (consumable_id, now, delta, cleaned_reason, validated_amount, actor.user_id),
        )
        log_id = int(log_cursor.lastrowid)

        if validated_amount > 0:
            if delta < 0:
                conn.execute(
                    """
                    INSERT INTO ledger_entries (
                        entry_date, entry_type, category, payment_mode,
                        amount, description, reference_id, created_by
                    )
                    VALUES (?, 'credit', 'consumable_sale', 'cash', ?, ?, ?, ?);
                    """,
                    (
                        now,
                        validated_amount,
                        f"{row['name']} ({abs(delta)} {row['unit']}): {cleaned_reason}",
                        f"consumable_log:{log_id}",
                        actor.user_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO ledger_entries (
                        entry_date, entry_type, category, payment_mode,
                        amount, description, reference_id, created_by
                    )
                    VALUES (?, 'debit', 'consumable_restock', 'cash', ?, ?, ?, ?);
                    """,
                    (
                        now,
                        validated_amount,
                        f"{row['name']} (+{delta} {row['unit']}): {cleaned_reason}",
                        f"consumable_log:{log_id}",
                        actor.user_id,
                    ),
                )

    return {
        "consumable_id": consumable_id,
        "name": str(row["name"]),
        "unit": str(row["unit"]),
        "qty_delta": delta,
        "current_qty": new_qty,
        "log_id": log_id,
    }


def get_monthly_summary(conn: sqlite3.Connection, year: int, month: int) -> dict[str, Any]:
    """Compute deterministic financial, stock reconciliation, consumable, and shortage totals for YYYY-MM."""
    _require_exact_int(year, "year", minimum=2000)
    _require_exact_int(month, "month", minimum=1)
    if month > 12:
        raise ValueError(f"month must be between 1 and 12, got {month}.")

    month_prefix = f"{year:04d}-{month:02d}"
    month_start = f"{month_prefix}-01"
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    next_month_start = f"{next_year:04d}-{next_month:02d}-01"
    month_label = f"{calendar.month_name[month]} {year}"

    # 1. Sales breakdown by payment mode
    sales_by_mode: dict[str, float] = {
        "cash": 0.0,
        "upi": 0.0,
        "card": 0.0,
        "credit": 0.0,
        "total_sales": 0.0,
    }
    mode_rows = conn.execute(
        """
        SELECT payment_mode, ROUND(COALESCE(SUM(total_amount), 0), 2) AS amt
        FROM sales
        WHERE substr(sold_at, 1, 7) = ?
          AND status = 'active'
        GROUP BY payment_mode;
        """,
        (month_prefix,),
    ).fetchall()
    for r in mode_rows:
        mode = str(r["payment_mode"])
        if mode in sales_by_mode:
            sales_by_mode[mode] = round(float(r["amt"]), 2)
    sales_by_mode["total_sales"] = round(
        sales_by_mode["cash"]
        + sales_by_mode["upi"]
        + sales_by_mode["card"]
        + sales_by_mode["credit"],
        2,
    )

    # 2. Ledger totals (credits vs KSBCL purchases vs operating expenses)
    ledger_agg = conn.execute(
        """
        SELECT
            ROUND(COALESCE(SUM(CASE WHEN entry_type = 'credit' THEN amount ELSE 0 END), 0), 2) AS total_credits,
            ROUND(COALESCE(SUM(CASE WHEN entry_type = 'debit' AND category = 'ksbcl_purchase' THEN amount ELSE 0 END), 0), 2) AS ksbcl_purchases,
            ROUND(COALESCE(SUM(CASE WHEN entry_type = 'debit' AND category != 'ksbcl_purchase' THEN amount ELSE 0 END), 0), 2) AS operating_expenses
        FROM ledger_entries
        WHERE substr(entry_date, 1, 7) = ?;
        """,
        (month_prefix,),
    ).fetchone()
    total_credits = round(float(ledger_agg["total_credits"]), 2)
    ksbcl_purchases = round(float(ledger_agg["ksbcl_purchases"]), 2)
    operating_expenses = round(float(ledger_agg["operating_expenses"]), 2)
    total_debits = round(ksbcl_purchases + operating_expenses, 2)
    net_balance = round(total_credits - total_debits, 2)

    ledger_rows = conn.execute(
        """
        SELECT l.*, u.username AS created_by_username
        FROM ledger_entries l
        LEFT JOIN users u ON u.id = l.created_by
        WHERE substr(l.entry_date, 1, 7) = ?
        ORDER BY l.entry_date ASC, l.id ASC;
        """,
        (month_prefix,),
    ).fetchall()

    # 3. Excise-style Stock Reconciliation derived deterministically from audit logs + sales + skus
    sku_rows = conn.execute(
        """
        SELECT id, brand_name, category, size_ml, bottles_per_case, sealed_bottles, open_ml
        FROM skus
        ORDER BY brand_name ASC, size_ml ASC;
        """
    ).fetchall()

    stock_reconciliation: list[dict[str, Any]] = []
    for sku in sku_rows:
        sku_id = int(sku["id"])
        opening_row = conn.execute(
            """
            SELECT sealed_after, open_ml_after
            FROM stock_audit_log
            WHERE sku_id = ? AND logged_at < ?
            ORDER BY logged_at DESC, id DESC
            LIMIT 1;
            """,
            (sku_id, month_start),
        ).fetchone()
        opening_sealed = int(opening_row["sealed_after"]) if opening_row is not None else 0
        opening_open_ml = int(opening_row["open_ml_after"]) if opening_row is not None else 0

        closing_row = conn.execute(
            """
            SELECT sealed_after, open_ml_after
            FROM stock_audit_log
            WHERE sku_id = ? AND logged_at < ?
            ORDER BY logged_at DESC, id DESC
            LIMIT 1;
            """,
            (sku_id, next_month_start),
        ).fetchone()
        if closing_row is not None:
            closing_sealed = int(closing_row["sealed_after"])
            closing_open_ml = int(closing_row["open_ml_after"])
        else:
            closing_sealed = int(sku["sealed_bottles"])
            closing_open_ml = int(sku["open_ml"])

        recv_row = conn.execute(
            """
            SELECT COALESCE(SUM(sealed_delta), 0) AS received
            FROM stock_audit_log
            WHERE sku_id = ?
              AND substr(logged_at, 1, 7) = ?
              AND sealed_delta > 0
              AND action_type != 'sale_void_restock';
            """,
            (sku_id, month_prefix),
        ).fetchone()
        received_bottles = int(recv_row["received"])

        sale_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(pour_ml * quantity), 0) AS sold_ml,
                ROUND(COALESCE(SUM(total_amount), 0), 2) AS revenue
            FROM sales
            WHERE sku_id = ?
              AND substr(sold_at, 1, 7) = ?
              AND status = 'active';
            """,
            (sku_id, month_prefix),
        ).fetchone()

        stock_reconciliation.append(
            {
                "sku_id": sku_id,
                "brand_name": str(sku["brand_name"]),
                "category": str(sku["category"]),
                "size_ml": int(sku["size_ml"]),
                "bottles_per_case": int(sku["bottles_per_case"]),
                "opening_sealed": opening_sealed,
                "opening_open_ml": opening_open_ml,
                "received_bottles": received_bottles,
                "sold_ml": int(sale_row["sold_ml"]),
                "closing_sealed": closing_sealed,
                "closing_open_ml": closing_open_ml,
                "revenue": round(float(sale_row["revenue"]), 2),
            }
        )

    # 4. Consumables summary
    consumable_rows = conn.execute(
        "SELECT id, name, unit, current_qty, unit_price FROM consumables ORDER BY name ASC;"
    ).fetchall()
    consumables_summary: list[dict[str, Any]] = []
    for c in consumable_rows:
        cid = int(c["id"])
        agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN qty_delta > 0 THEN qty_delta ELSE 0 END), 0) AS added,
                COALESCE(SUM(CASE WHEN qty_delta < 0 THEN -qty_delta ELSE 0 END), 0) AS used,
                ROUND(COALESCE(SUM(CASE WHEN qty_delta < 0 THEN amount ELSE 0 END), 0), 2) AS sales_amount,
                ROUND(COALESCE(SUM(CASE WHEN qty_delta > 0 THEN amount ELSE 0 END), 0), 2) AS restock_cost
            FROM consumable_logs
            WHERE consumable_id = ? AND substr(logged_at, 1, 7) = ?;
            """,
            (cid, month_prefix),
        ).fetchone()
        consumables_summary.append(
            {
                "id": cid,
                "name": str(c["name"]),
                "unit": str(c["unit"]),
                "current_qty": int(c["current_qty"]),
                "unit_price": round(float(c["unit_price"]), 2),
                "monthly_added": int(agg["added"]),
                "monthly_used": int(agg["used"]),
                "monthly_sales_amount": round(float(agg["sales_amount"]), 2),
                "monthly_restock_cost": round(float(agg["restock_cost"]), 2),
            }
        )

    # 5. Pending KSBCL shortages
    pending_shortages = get_pending_shortages(conn)

    # 6. Monthly Voids, Replacements & Wastage audit summary
    reversal_rows = conn.execute(
        """
        SELECT
            s.id AS sale_id,
            s.bill_no,
            s.sold_at,
            s.reversed_at,
            s.status,
            s.void_reason,
            s.restocked,
            sk.brand_name AS original_brand,
            sk.size_ml AS original_size_ml,
            s.pour_ml,
            s.quantity,
            s.total_amount AS original_amount,
            s.payment_mode,
            s.replaced_by_sale_id,
            rsk.brand_name AS replacement_brand,
            rs.total_amount AS replacement_amount,
            u_cash.username AS cashier_username,
            u_auth.username AS authorizer_username
        FROM sales s
        JOIN skus sk ON sk.id = s.sku_id
        LEFT JOIN sales rs ON rs.id = s.replaced_by_sale_id
        LEFT JOIN skus rsk ON rsk.id = rs.sku_id
        LEFT JOIN users u_cash ON u_cash.id = s.cashier_id
        LEFT JOIN users u_auth ON u_auth.id = s.reversed_by
        WHERE s.status IN ('voided', 'replaced')
          AND substr(COALESCE(s.reversed_at, s.sold_at), 1, 7) = ?
        ORDER BY COALESCE(s.reversed_at, s.sold_at) ASC, s.id ASC;
        """,
        (month_prefix,),
    ).fetchall()
    reversal_items = [dict(r) for r in reversal_rows]
    reversals_summary = {
        "void_count": sum(1 for r in reversal_items if r["status"] == "voided"),
        "void_amount": round(
            sum(float(r["original_amount"]) for r in reversal_items if r["status"] == "voided"), 2
        ),
        "replacement_count": sum(1 for r in reversal_items if r["status"] == "replaced"),
        "replacement_amount": round(
            sum(float(r["original_amount"]) for r in reversal_items if r["status"] == "replaced"), 2
        ),
        "wastage_count": sum(1 for r in reversal_items if int(r["restocked"]) == 0),
        "items": reversal_items,
    }

    return {
        "year": year,
        "month": month,
        "month_prefix": month_prefix,
        "month_label": month_label,
        "sales_by_mode": sales_by_mode,
        "total_credits": total_credits,
        "total_debits": total_debits,
        "ksbcl_purchases": ksbcl_purchases,
        "operating_expenses": operating_expenses,
        "net_balance": net_balance,
        "stock_reconciliation": stock_reconciliation,
        "consumables_summary": consumables_summary,
        "pending_shortages": pending_shortages,
        "reversals_summary": reversals_summary,
        "ledger_entries": [dict(r) for r in ledger_rows],
    }
