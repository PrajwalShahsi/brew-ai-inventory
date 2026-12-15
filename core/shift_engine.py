"""Deterministic cashier shift lifecycle, cash handover reconciliation, and shift audit log."""

from __future__ import annotations

import sqlite3
from typing import Any

from core.auth import AuthSession, require_admin, require_authenticated
from core.db import atomic_transaction, utc_now_iso


class ShiftError(Exception):
    """Raised when a shift open/close operation violates shift lifecycle rules."""


def _validate_non_negative_amount(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a number, got {type(value).__name__}.")
    amount = float(value)
    if amount < 0:
        raise ValueError(f"{field_name} must be >= 0, got {amount}.")
    return round(amount, 2)


def get_active_shift(conn: sqlite3.Connection, user_id: int) -> dict[str, Any] | None:
    """Return the currently open shift for ``user_id``, or ``None`` if no shift is open."""
    row = conn.execute(
        """
        SELECT s.*, u.username AS cashier_username
        FROM cashier_shifts s
        JOIN users u ON u.id = s.cashier_id
        WHERE s.cashier_id = ? AND s.status = 'open'
        ORDER BY s.id DESC
        LIMIT 1;
        """,
        (int(user_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def open_shift(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    opening_cash: float,
) -> dict[str, Any]:
    """Open a new cashier shift with an opening cash float (rejects if already open)."""
    actor = require_authenticated(session)
    float_cash = _validate_non_negative_amount(opening_cash, "opening_cash")
    now = utc_now_iso()

    with atomic_transaction(conn):
        existing = conn.execute(
            "SELECT id FROM cashier_shifts WHERE cashier_id = ? AND status = 'open' LIMIT 1;",
            (actor.user_id,),
        ).fetchone()
        if existing is not None:
            raise ShiftError(
                f"User {actor.username!r} already has an open shift (shift_id={existing['id']})."
            )

        cursor = conn.execute(
            """
            INSERT INTO cashier_shifts (
                cashier_id, opened_at, opening_cash,
                expected_cash, upi_total, card_total, credit_total, status
            )
            VALUES (?, ?, ?, ?, 0, 0, 0, 'open');
            """,
            (actor.user_id, now, float_cash, float_cash),
        )
        shift_id = int(cursor.lastrowid)
        row = conn.execute(
            """
            SELECT s.*, u.username AS cashier_username
            FROM cashier_shifts s
            JOIN users u ON u.id = s.cashier_id
            WHERE s.id = ?;
            """,
            (shift_id,),
        ).fetchone()
        return dict(row)


def close_shift(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    actual_cash: float,
    notes: str = "",
) -> dict[str, Any]:
    """Atomically reconcile payment totals, compute cash variance, and freeze the open shift."""
    actor = require_authenticated(session)
    counted_cash = _validate_non_negative_amount(actual_cash, "actual_cash")
    closed_at = utc_now_iso()

    with atomic_transaction(conn):
        shift = conn.execute(
            """
            SELECT * FROM cashier_shifts
            WHERE cashier_id = ? AND status = 'open'
            ORDER BY id DESC
            LIMIT 1;
            """,
            (actor.user_id,),
        ).fetchone()
        if shift is None:
            raise ShiftError(f"No open shift found for user {actor.username!r}.")

        shift_id = int(shift["id"])
        opened_at = str(shift["opened_at"])
        opening_cash = round(float(shift["opening_cash"]), 2)

        # Sum ONLY active sales recorded by this cashier during the active shift window
        mode_rows = conn.execute(
            """
            SELECT payment_mode, ROUND(COALESCE(SUM(total_amount), 0), 2) AS amt
            FROM sales
            WHERE cashier_id = ?
              AND status = 'active'
              AND sold_at >= ?
              AND sold_at <= ?
            GROUP BY payment_mode;
            """,
            (actor.user_id, opened_at, closed_at),
        ).fetchall()

        totals = {"cash": 0.0, "upi": 0.0, "card": 0.0, "credit": 0.0}
        for r in mode_rows:
            mode = str(r["payment_mode"])
            if mode in totals:
                totals[mode] = round(float(r["amt"]), 2)

        # Subtract cross-shift cash refunds paid out during this shift for sales made before opened_at
        cross_refund_row = conn.execute(
            """
            SELECT ROUND(COALESCE(SUM(total_amount), 0), 2) AS amt
            FROM sales
            WHERE status IN ('voided', 'replaced')
              AND payment_mode = 'cash'
              AND sold_at < ?
              AND reversed_at >= ?
              AND reversed_at <= ?;
            """,
            (opened_at, opened_at, closed_at),
        ).fetchone()
        cross_shift_cash_refunds = round(float(cross_refund_row["amt"]), 2)

        # Audit counts of voids, replacements, and wastage reversed during this shift window
        rev_agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'voided' THEN 1 ELSE 0 END), 0) AS void_count,
                ROUND(COALESCE(SUM(CASE WHEN status = 'voided' THEN total_amount ELSE 0 END), 0), 2) AS void_amount,
                COALESCE(SUM(CASE WHEN status = 'replaced' THEN 1 ELSE 0 END), 0) AS replacement_count,
                COALESCE(SUM(CASE WHEN status IN ('voided', 'replaced') AND restocked = 0 THEN 1 ELSE 0 END), 0) AS wastage_count
            FROM sales
            WHERE status IN ('voided', 'replaced')
              AND reversed_at >= ?
              AND reversed_at <= ?
              AND (cashier_id = ? OR reversed_by = ?);
            """,
            (opened_at, closed_at, actor.user_id, actor.user_id),
        ).fetchone()

        expected_cash = round(opening_cash + totals["cash"] - cross_shift_cash_refunds, 2)
        cash_variance = round(counted_cash - expected_cash, 2)

        conn.execute(
            """
            UPDATE cashier_shifts
            SET closed_at = ?,
                expected_cash = ?,
                actual_cash = ?,
                cash_variance = ?,
                upi_total = ?,
                card_total = ?,
                credit_total = ?,
                status = 'closed',
                notes = ?
            WHERE id = ?;
            """,
            (
                closed_at,
                expected_cash,
                counted_cash,
                cash_variance,
                totals["upi"],
                totals["card"],
                totals["credit"],
                (notes or "").strip(),
                shift_id,
            ),
        )

        updated = conn.execute(
            """
            SELECT s.*, u.username AS cashier_username
            FROM cashier_shifts s
            JOIN users u ON u.id = s.cashier_id
            WHERE s.id = ?;
            """,
            (shift_id,),
        ).fetchone()
        summary = dict(updated)
        summary["cash_sales"] = totals["cash"]
        summary["cross_shift_cash_refunds"] = cross_shift_cash_refunds
        summary["void_count"] = int(rev_agg["void_count"])
        summary["void_amount"] = round(float(rev_agg["void_amount"]), 2)
        summary["replacement_count"] = int(rev_agg["replacement_count"])
        summary["wastage_count"] = int(rev_agg["wastage_count"])
        return summary


def list_shifts(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return recent cashier shift audit records (ADMIN ONLY)."""
    require_admin(session)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer >= 1.")
    rows = conn.execute(
        """
        SELECT s.*, u.username AS cashier_username
        FROM cashier_shifts s
        JOIN users u ON u.id = s.cashier_id
        ORDER BY s.id DESC
        LIMIT ?;
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]
