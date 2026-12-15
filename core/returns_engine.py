"""Append-only sale voids, returns, physical stock rollbacks, and atomic replacements."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from typing import Any

from core.auth import (
    AuthSession,
    PermissionDeniedError,
    authenticate,
    require_admin,
    require_authenticated,
)
from core.db import atomic_transaction, utc_now_iso
from core.inventory_engine import record_sale

REVERSAL_REASONS: tuple[str, ...] = (
    "Mis-scan",
    "Wrong ML",
    "Customer Changed Mind",
    "Damaged / Spoiled",
)


class SaleAlreadyReversedError(ValueError):
    """Raised when attempting to void or replace a sale that is no longer active."""


class AdminOverrideRequiredError(PermissionDeniedError):
    """Raised when a cashier reversal requires valid Admin override credentials."""


def _parse_utc_iso(ts: str) -> datetime:
    cleaned = (ts or "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _authorize_reversal(
    conn: sqlite3.Connection,
    session: AuthSession,
    sale_row: sqlite3.Row,
    now_dt: datetime,
    admin_override: tuple[str, str] | None,
    grace_window_sec: int,
) -> int:
    """Authorize a reversal under the anti-theft 5-minute grace window & Admin override rules."""
    if session.is_admin:
        return int(session.user_id)

    sold_dt = _parse_utc_iso(str(sale_row["sold_at"]))
    age_sec = (now_dt - sold_dt).total_seconds()
    same_cashier = int(sale_row["cashier_id"]) == int(session.user_id)

    if same_cashier and age_sec <= float(grace_window_sec):
        return int(session.user_id)

    if admin_override is not None:
        if isinstance(admin_override, (tuple, list)) and len(admin_override) == 2:
            ov_user, ov_pass = admin_override
            override_session = authenticate(conn, str(ov_user), str(ov_pass))
            if override_session is not None and override_session.is_admin:
                return int(override_session.user_id)
        raise AdminOverrideRequiredError("Invalid Admin override credentials.")

    if not same_cashier:
        raise AdminOverrideRequiredError(
            "Admin override required: cashiers cannot reverse another cashier's sale."
        )
    raise AdminOverrideRequiredError(
        f"Admin override required: sale is older than the {grace_window_sec}s grace window."
    )


def _rollback_stock_locked(
    conn: sqlite3.Connection,
    sale_row: sqlite3.Row,
    sku_row: sqlite3.Row,
    *,
    restock: bool,
    authorizer_id: int,
    now_iso: str,
    note_prefix: str,
) -> dict[str, Any]:
    """Execute exact deterministic stock rollback across all 4 bar edge cases."""
    sku_id = int(sku_row["id"])
    size_ml = int(sku_row["size_ml"])
    cur_sealed = int(sku_row["sealed_bottles"])
    cur_open_ml = int(sku_row["open_ml"])
    pour_ml = int(sale_row["pour_ml"])
    quantity = int(sale_row["quantity"])
    tag_code = sale_row["tag_code"]
    returned_ml = pour_ml * quantity

    # Case 4: Non-restock wastage / damaged / spoiled -> zero stock mutation
    if not restock:
        conn.execute(
            """
            INSERT INTO stock_audit_log (
                logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
                sealed_after, open_ml_after, actor_id, note
            )
            VALUES (?, ?, 'wastage_void', 0, 0, ?, ?, ?, ?);
            """,
            (
                now_iso,
                sku_id,
                cur_sealed,
                cur_open_ml,
                authorizer_id,
                f"{note_prefix}: non-restock wastage ({pour_ml}ml x {quantity})",
            ),
        )
        return {
            "sealed_bottles": cur_sealed,
            "open_ml": cur_open_ml,
            "tag_code": tag_code,
            "tag_remaining_ml": None,
            "action_type": "wastage_void",
        }

    # Case 3: Tagged bottle sale -> restore ml directly to open_bottle_tags & re-open if empty
    if tag_code is not None:
        tag_row = conn.execute(
            "SELECT remaining_ml, status FROM open_bottle_tags WHERE tag_code = ?;",
            (tag_code,),
        ).fetchone()
        if tag_row is None:
            raise ValueError(f"Linked open bottle tag {tag_code!r} not found.")
        new_remaining = min(size_ml, int(tag_row["remaining_ml"]) + returned_ml)
        conn.execute(
            """
            UPDATE open_bottle_tags
            SET remaining_ml = ?, status = 'open', closed_at = NULL
            WHERE tag_code = ?;
            """,
            (new_remaining, tag_code),
        )
        conn.execute(
            """
            INSERT INTO stock_audit_log (
                logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
                sealed_after, open_ml_after, actor_id, note
            )
            VALUES (?, ?, 'sale_void_restock', 0, 0, ?, ?, ?, ?);
            """,
            (
                now_iso,
                sku_id,
                cur_sealed,
                cur_open_ml,
                authorizer_id,
                f"{note_prefix}: restored {returned_ml}ml to tag {tag_code} (now {new_remaining}ml, open)",
            ),
        )
        return {
            "sealed_bottles": cur_sealed,
            "open_ml": cur_open_ml,
            "tag_code": str(tag_code),
            "tag_remaining_ml": new_remaining,
            "tag_status": "open",
            "action_type": "sale_void_restock",
        }

    # Case 1: Full sealed bottle sale -> restore +quantity directly to sealed_bottles (open_ml untouched)
    if pour_ml == size_ml:
        new_sealed = cur_sealed + quantity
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
            VALUES (?, ?, 'sale_void_restock', ?, 0, ?, ?, ?, ?);
            """,
            (
                now_iso,
                sku_id,
                quantity,
                new_sealed,
                cur_open_ml,
                authorizer_id,
                f"{note_prefix}: restored +{quantity} sealed bottle(s) ({size_ml}ml)",
            ),
        )
        return {
            "sealed_bottles": new_sealed,
            "open_ml": cur_open_ml,
            "tag_code": None,
            "tag_remaining_ml": None,
            "action_type": "sale_void_restock",
        }

    # Case 2: Untagged partial peg -> roll combined_ml back into sealed bottles when >= size_ml
    combined_ml = cur_open_ml + returned_ml
    bottles_restored = combined_ml // size_ml
    new_open_ml = combined_ml % size_ml
    new_sealed = cur_sealed + bottles_restored
    open_ml_delta = new_open_ml - cur_open_ml

    conn.execute(
        "UPDATE skus SET sealed_bottles = ?, open_ml = ? WHERE id = ?;",
        (new_sealed, new_open_ml, sku_id),
    )
    conn.execute(
        """
        INSERT INTO stock_audit_log (
            logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
            sealed_after, open_ml_after, actor_id, note
        )
        VALUES (?, ?, 'sale_void_restock', ?, ?, ?, ?, ?, ?);
        """,
        (
            now_iso,
            sku_id,
            bottles_restored,
            open_ml_delta,
            new_sealed,
            new_open_ml,
            authorizer_id,
            f"{note_prefix}: restored {returned_ml}ml (+{bottles_restored} sealed, open {new_open_ml}ml)",
        ),
    )
    return {
        "sealed_bottles": new_sealed,
        "open_ml": new_open_ml,
        "tag_code": None,
        "tag_remaining_ml": None,
        "action_type": "sale_void_restock",
    }


def void_sale(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    sale_id: int,
    reason: str,
    restock: bool = True,
    admin_override: tuple[str, str] | None = None,
    grace_window_sec: int = 300,
) -> dict[str, Any]:
    """Append-only sale void with anti-theft authorization, 4-case stock rollback, and ledger reversal."""
    actor = require_authenticated(session)
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise ValueError("A reversal reason is required.")

    now_iso = utc_now_iso()
    now_dt = _parse_utc_iso(now_iso)

    with atomic_transaction(conn):
        sale_row = conn.execute("SELECT * FROM sales WHERE id = ?;", (int(sale_id),)).fetchone()
        if sale_row is None:
            raise ValueError(f"Sale id={sale_id} not found.")
        if str(sale_row["status"]) != "active":
            raise SaleAlreadyReversedError(
                f"Sale #{sale_id} is already {sale_row['status']!r} and cannot be reversed again."
            )

        sku_row = conn.execute(
            "SELECT * FROM skus WHERE id = ?;", (int(sale_row["sku_id"]),)
        ).fetchone()
        if sku_row is None:
            raise ValueError(f"SKU id={sale_row['sku_id']} not found for sale #{sale_id}.")

        authorizer_id = _authorize_reversal(
            conn,
            actor,
            sale_row,
            now_dt,
            admin_override,
            grace_window_sec,
        )

        stock_after = _rollback_stock_locked(
            conn,
            sale_row,
            sku_row,
            restock=bool(restock),
            authorizer_id=authorizer_id,
            now_iso=now_iso,
            note_prefix=f"Void Sale #{sale_id} ({cleaned_reason})",
        )

        conn.execute(
            """
            UPDATE sales
            SET status = 'voided',
                void_reason = ?,
                restocked = ?,
                reversed_by = ?,
                reversed_at = ?
            WHERE id = ?;
            """,
            (
                cleaned_reason,
                1 if restock else 0,
                authorizer_id,
                now_iso,
                int(sale_id),
            ),
        )

        refund_amount = round(float(sale_row["total_amount"]), 2)
        payment_mode = str(sale_row["payment_mode"])
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_date, entry_type, category, payment_mode,
                amount, description, reference_id, created_by
            )
            VALUES (?, 'debit', 'sale_void_reversal', ?, ?, ?, ?, ?);
            """,
            (
                now_iso,
                payment_mode,
                refund_amount,
                f"Void Sale #{sale_id}: {sku_row['brand_name']} ({cleaned_reason})",
                f"SALE-{sale_id}",
                authorizer_id,
            ),
        )

    return {
        "sale_id": int(sale_id),
        "status": "voided",
        "reason": cleaned_reason,
        "refund_amount": refund_amount,
        "payment_mode": payment_mode,
        "restocked": bool(restock),
        "stock_after": stock_after,
        "authorized_by": authorizer_id,
        "reversed_at": now_iso,
    }


def replace_sale(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    original_sale_id: int,
    new_sku_id: int,
    new_pour_ml: int,
    new_quantity: int = 1,
    new_payment_mode: str | None = None,
    new_customer_name: str | None = None,
    new_tag_code: str | None = None,
    reason: str = "Customer Changed Mind",
    restock_original: bool = True,
    admin_override: tuple[str, str] | None = None,
    grace_window_sec: int = 300,
) -> dict[str, Any]:
    """Atomically reverse an active sale and record its replacement in ONE SQLite transaction."""
    actor = require_authenticated(session)
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise ValueError("A replacement reason is required.")

    now_iso = utc_now_iso()
    now_dt = _parse_utc_iso(now_iso)

    with atomic_transaction(conn):
        sale_row = conn.execute(
            "SELECT * FROM sales WHERE id = ?;", (int(original_sale_id),)
        ).fetchone()
        if sale_row is None:
            raise ValueError(f"Original sale id={original_sale_id} not found.")
        if str(sale_row["status"]) != "active":
            raise SaleAlreadyReversedError(
                f"Sale #{original_sale_id} is already {sale_row['status']!r} and cannot be replaced."
            )

        sku_row = conn.execute(
            "SELECT * FROM skus WHERE id = ?;", (int(sale_row["sku_id"]),)
        ).fetchone()
        if sku_row is None:
            raise ValueError(f"SKU id={sale_row['sku_id']} not found.")

        authorizer_id = _authorize_reversal(
            conn,
            actor,
            sale_row,
            now_dt,
            admin_override,
            grace_window_sec,
        )

        # 1. Roll back original physical stock (rolls back cleanly if step 2 fails!)
        original_stock_after = _rollback_stock_locked(
            conn,
            sale_row,
            sku_row,
            restock=bool(restock_original),
            authorizer_id=authorizer_id,
            now_iso=now_iso,
            note_prefix=f"Replace Sale #{original_sale_id} ({cleaned_reason})",
        )

        # 2. Record the new replacement sale (raises InsufficientStockError / PriceNotFoundError -> rolls back ALL)
        effective_mode = (new_payment_mode or str(sale_row["payment_mode"])).strip()
        effective_customer = (
            new_customer_name if new_customer_name is not None else sale_row["customer_name"]
        )
        new_sale = record_sale(
            conn,
            actor,
            sku_id=int(new_sku_id),
            pour_ml=int(new_pour_ml),
            quantity=int(new_quantity),
            payment_mode=effective_mode,
            customer_name=effective_customer,
            tag_code=new_tag_code,
            bill_no=sale_row["bill_no"],
        )
        new_sale_id = int(new_sale["sale_id"])

        # 3. Mark original sale as 'replaced' and link replaced_by_sale_id
        conn.execute(
            """
            UPDATE sales
            SET status = 'replaced',
                void_reason = ?,
                restocked = ?,
                reversed_by = ?,
                reversed_at = ?,
                replaced_by_sale_id = ?
            WHERE id = ?;
            """,
            (
                cleaned_reason,
                1 if restock_original else 0,
                authorizer_id,
                now_iso,
                new_sale_id,
                int(original_sale_id),
            ),
        )

        # 4. Insert balancing debit for original sale in ledger_entries
        old_total = round(float(sale_row["total_amount"]), 2)
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_date, entry_type, category, payment_mode,
                amount, description, reference_id, created_by
            )
            VALUES (?, 'debit', 'sale_replacement_reversal', ?, ?, ?, ?, ?);
            """,
            (
                now_iso,
                str(sale_row["payment_mode"]),
                old_total,
                f"Replaced Sale #{original_sale_id} -> Sale #{new_sale_id} ({cleaned_reason})",
                f"SALE-{original_sale_id}",
                authorizer_id,
            ),
        )

    new_total = round(float(new_sale["total_amount"]), 2)
    price_delta = round(new_total - old_total, 2)
    if price_delta > 0:
        settlement_action = "collect_extra"
        settlement_message = f"Collect ₹{price_delta:,.2f} extra from customer"
    elif price_delta < 0:
        settlement_action = "refund_difference"
        settlement_message = f"Refund ₹{abs(price_delta):,.2f} to customer"
    else:
        settlement_action = "even_swap"
        settlement_message = "Even swap — ₹0.00 difference"

    return {
        "original_sale_id": int(original_sale_id),
        "new_sale_id": new_sale_id,
        "new_sale": new_sale,
        "old_total": old_total,
        "new_total": new_total,
        "price_delta": price_delta,
        "settlement_action": settlement_action,
        "settlement_message": settlement_message,
        "reason": cleaned_reason,
        "restocked_original": bool(restock_original),
        "original_stock_after": original_stock_after,
        "authorized_by": authorizer_id,
        "reversed_at": now_iso,
    }


def list_reversals(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return full audit rows for all voided and replaced sales (ADMIN ONLY)."""
    require_admin(session)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer >= 1.")

    rows = conn.execute(
        """
        SELECT
            s.id AS sale_id,
            s.bill_no,
            s.sold_at,
            s.reversed_at,
            s.status,
            s.void_reason,
            s.restocked,
            s.sku_id,
            sk.brand_name AS original_brand,
            sk.size_ml AS original_size_ml,
            s.pour_ml,
            s.quantity,
            s.total_amount AS original_amount,
            s.payment_mode,
            s.replaced_by_sale_id,
            rs.sku_id AS replacement_sku_id,
            rsk.brand_name AS replacement_brand,
            rsk.size_ml AS replacement_size_ml,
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
        ORDER BY COALESCE(s.reversed_at, s.sold_at) DESC, s.id DESC
        LIMIT ?;
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]
