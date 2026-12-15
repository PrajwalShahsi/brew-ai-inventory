"""Deterministic integer inventory, versioned pricing, tagged bottle, and sales engine."""

from __future__ import annotations

import sqlite3
from typing import Any

from core.auth import AuthSession, require_admin, require_authenticated
from core.db import atomic_transaction, utc_now_iso

KSBCL_DEFAULT_BOTTLES_PER_CASE: dict[int, int] = {
    60: 150,
    90: 96,
    100: 90,
    180: 48,
    250: 36,
    375: 24,
    750: 12,
    700: 12,
    1000: 12,
    330: 24,
    500: 24,
    650: 12,
}
KSBCL_DEFAULT_PACK_SIZES: dict[int, int] = KSBCL_DEFAULT_BOTTLES_PER_CASE

VALID_CATEGORIES = frozenset(
    {"Whisky", "Brandy", "Rum", "Vodka", "Gin", "Wine", "Beer", "Other"}
)
VALID_PAYMENT_MODES = frozenset({"cash", "upi", "card", "credit"})


class InventoryError(Exception):
    """Base error for inventory and billing operations."""


class SkuNotFoundError(InventoryError):
    """Raised when a requested SKU does not exist or is inactive."""


class TagNotFoundError(InventoryError):
    """Raised when an open bottle tag code cannot be found."""


class InsufficientStockError(InventoryError):
    """Raised when stock is insufficient to fulfill an operation."""


class PriceNotFoundError(InventoryError):
    """Raised when no versioned selling price exists for a SKU + pour size."""


def _require_exact_int(value: Any, field_name: str, *, minimum: int = 0) -> int:
    """Validate that a value is a strict integer (not bool or float) >= minimum."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an exact integer, got {type(value).__name__}.")
    if value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {value}.")
    return value


def get_default_bottles_per_case(size_ml: int) -> int:
    """Return the standard KSBCL bottles-per-case count for a known bottle size."""
    _require_exact_int(size_ml, "size_ml", minimum=1)
    if size_ml not in KSBCL_DEFAULT_BOTTLES_PER_CASE:
        raise ValueError(
            f"No default bottles_per_case for size_ml={size_ml}; pass bottles_per_case explicitly."
        )
    return KSBCL_DEFAULT_BOTTLES_PER_CASE[size_ml]


def format_stock_display(
    sealed_bottles: int,
    bottles_per_case: int,
    open_ml: int = 0,
) -> dict[str, Any]:
    """Convert exact integer sealed bottles + open ml into cases/loose + readable string."""
    _require_exact_int(sealed_bottles, "sealed_bottles", minimum=0)
    _require_exact_int(bottles_per_case, "bottles_per_case", minimum=1)
    _require_exact_int(open_ml, "open_ml", minimum=0)

    cases = sealed_bottles // bottles_per_case
    loose_bottles = sealed_bottles % bottles_per_case

    case_label = "Case" if cases == 1 else "Cases"
    bottle_label = "Btl" if loose_bottles == 1 else "Btls"
    display = f"{cases} {case_label}, {loose_bottles} {bottle_label}"
    if open_ml > 0:
        display += f" + {open_ml} ml Open"

    return {
        "cases": cases,
        "loose_bottles": loose_bottles,
        "total_sealed_bottles": sealed_bottles,
        "open_ml": open_ml,
        "display": display,
    }


def add_sku(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    brand_name: str,
    size_ml: int,
    category: str = "Other",
    bottles_per_case: int | None = None,
    ksbcl_code: str | None = None,
    barcode: str | None = None,
    empty_weight_g: float | None = None,
    full_weight_g: float | None = None,
) -> int:
    """Create a new liquor SKU (admin only) and return its ``sku_id``."""
    require_admin(session)

    cleaned_brand = brand_name.strip()
    if not cleaned_brand:
        raise ValueError("brand_name must be non-empty.")
    if category not in VALID_CATEGORIES:
        raise ValueError(f"Invalid category {category!r}; must be one of {sorted(VALID_CATEGORIES)}.")

    _require_exact_int(size_ml, "size_ml", minimum=1)
    resolved_bpc = (
        get_default_bottles_per_case(size_ml)
        if bottles_per_case is None
        else _require_exact_int(bottles_per_case, "bottles_per_case", minimum=1)
    )

    cleaned_barcode = barcode.strip() if isinstance(barcode, str) and barcode.strip() else None
    cleaned_ksbcl = ksbcl_code.strip() if isinstance(ksbcl_code, str) and ksbcl_code.strip() else None
    now = utc_now_iso()

    with atomic_transaction(conn):
        cursor = conn.execute(
            """
            INSERT INTO skus (
                ksbcl_code, barcode, category, brand_name, size_ml,
                bottles_per_case, empty_weight_g, full_weight_g,
                sealed_bottles, open_ml, is_active, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 1, ?);
            """,
            (
                cleaned_ksbcl,
                cleaned_barcode,
                category,
                cleaned_brand,
                size_ml,
                resolved_bpc,
                empty_weight_g,
                full_weight_g,
                now,
            ),
        )
        return int(cursor.lastrowid)


def get_sku(conn: sqlite3.Connection, sku_id: int) -> dict[str, Any] | None:
    """Fetch a single SKU row as a dict, or ``None`` if not found."""
    row = conn.execute("SELECT * FROM skus WHERE id = ?;", (sku_id,)).fetchone()
    return dict(row) if row is not None else None


def find_sku_by_barcode(conn: sqlite3.Connection, barcode: str) -> dict[str, Any] | None:
    """Look up an active SKU by its exact barcode."""
    if not isinstance(barcode, str) or not barcode.strip():
        return None
    row = conn.execute(
        "SELECT * FROM skus WHERE barcode = ? AND is_active = 1;",
        (barcode.strip(),),
    ).fetchone()
    return dict(row) if row is not None else None


def search_skus(
    conn: sqlite3.Connection,
    query: str = "",
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Search active SKUs by brand name, KSBCL code, or barcode, optionally filtered by category."""
    clauses = ["is_active = 1"]
    params: list[Any] = []

    cleaned_query = query.strip() if query else ""
    if cleaned_query:
        like_term = f"%{cleaned_query}%"
        clauses.append("(brand_name LIKE ? OR ksbcl_code LIKE ? OR barcode LIKE ?)")
        params.extend([like_term, like_term, like_term])

    if category is not None:
        if category not in VALID_CATEGORIES:
            raise ValueError(f"Invalid category {category!r}.")
        clauses.append("category = ?")
        params.append(category)

    sql = f"SELECT * FROM skus WHERE {' AND '.join(clauses)} ORDER BY brand_name ASC, size_ml ASC;"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def set_price(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    sku_id: int,
    pour_ml: int,
    selling_price: float,
    cost_price: float = 0.0,
    effective_from: str | None = None,
) -> int:
    """Insert a new versioned selling price row into ``price_history`` (admin only).

    Historical rows are never modified or overwritten.
    """
    admin = require_admin(session)
    _require_exact_int(pour_ml, "pour_ml", minimum=1)
    if isinstance(selling_price, bool) or not isinstance(selling_price, (int, float)) or selling_price < 0:
        raise ValueError("selling_price must be a number >= 0.")
    if isinstance(cost_price, bool) or not isinstance(cost_price, (int, float)) or cost_price < 0:
        raise ValueError("cost_price must be a number >= 0.")

    sku = get_sku(conn, sku_id)
    if sku is None:
        raise SkuNotFoundError(f"SKU id={sku_id} not found.")

    eff_ts = effective_from if effective_from is not None else utc_now_iso()
    with atomic_transaction(conn):
        cursor = conn.execute(
            """
            INSERT INTO price_history (
                sku_id, pour_ml, selling_price, cost_price, effective_from, changed_by
            )
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (sku_id, pour_ml, float(selling_price), float(cost_price), eff_ts, admin.user_id),
        )
        return int(cursor.lastrowid)


def get_active_price(
    conn: sqlite3.Connection,
    sku_id: int,
    pour_ml: int,
    at_timestamp: str | None = None,
) -> dict[str, Any] | None:
    """Return the active ``price_history`` row for a SKU + pour size (latest at or before timestamp)."""
    _require_exact_int(pour_ml, "pour_ml", minimum=1)
    if at_timestamp is None:
        row = conn.execute(
            """
            SELECT * FROM price_history
            WHERE sku_id = ? AND pour_ml = ?
            ORDER BY effective_from DESC, id DESC
            LIMIT 1;
            """,
            (sku_id, pour_ml),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM price_history
            WHERE sku_id = ? AND pour_ml = ? AND effective_from <= ?
            ORDER BY effective_from DESC, id DESC
            LIMIT 1;
            """,
            (sku_id, pour_ml, at_timestamp),
        ).fetchone()
    return dict(row) if row is not None else None


def add_stock(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    sku_id: int,
    cases: int = 0,
    loose_bottles: int = 0,
    note: str = "",
) -> dict[str, int]:
    """Atomically add sealed stock to a SKU (admin only) without touching ``open_ml``."""
    admin = require_admin(session)
    _require_exact_int(cases, "cases", minimum=0)
    _require_exact_int(loose_bottles, "loose_bottles", minimum=0)
    if cases == 0 and loose_bottles == 0:
        raise ValueError("Must add at least 1 case or loose bottle.")

    now = utc_now_iso()
    with atomic_transaction(conn):
        row = conn.execute(
            "SELECT id, sealed_bottles, open_ml, bottles_per_case, is_active FROM skus WHERE id = ?;",
            (sku_id,),
        ).fetchone()
        if row is None or not row["is_active"]:
            raise SkuNotFoundError(f"Active SKU id={sku_id} not found.")

        bottles_per_case = int(row["bottles_per_case"])
        current_sealed = int(row["sealed_bottles"])
        current_open_ml = int(row["open_ml"])

        added_bottles = (cases * bottles_per_case) + loose_bottles
        new_sealed = current_sealed + added_bottles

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
            VALUES (?, ?, 'stock_in', ?, 0, ?, ?, ?, ?);
            """,
            (
                now,
                sku_id,
                added_bottles,
                new_sealed,
                current_open_ml,
                admin.user_id,
                note or f"Added {cases} cases, {loose_bottles} loose bottles",
            ),
        )

    return {
        "cases": new_sealed // bottles_per_case,
        "loose_bottles": new_sealed % bottles_per_case,
        "total_sealed_bottles": new_sealed,
        "open_ml": current_open_ml,
    }


def open_tagged_bottle(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    sku_id: int,
    note: str = "",
) -> dict[str, Any]:
    """Deduct 1 sealed bottle and register a uniquely tagged open bottle (e.g. ``BTL-0001``)."""
    actor = require_authenticated(session)
    now = utc_now_iso()

    with atomic_transaction(conn):
        row = conn.execute(
            "SELECT id, size_ml, sealed_bottles, open_ml, is_active FROM skus WHERE id = ?;",
            (sku_id,),
        ).fetchone()
        if row is None or not row["is_active"]:
            raise SkuNotFoundError(f"Active SKU id={sku_id} not found.")

        current_sealed = int(row["sealed_bottles"])
        current_open_ml = int(row["open_ml"])
        size_ml = int(row["size_ml"])

        if current_sealed < 1:
            raise InsufficientStockError(
                f"Cannot open tagged bottle for SKU id={sku_id}: no sealed bottles in stock."
            )

        new_sealed = current_sealed - 1
        conn.execute(
            "UPDATE skus SET sealed_bottles = ? WHERE id = ?;",
            (new_sealed, sku_id),
        )

        max_id_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM open_bottle_tags;").fetchone()
        next_num = int(max_id_row["max_id"]) + 1
        tag_code = f"BTL-{next_num:04d}"
        while conn.execute(
            "SELECT 1 FROM open_bottle_tags WHERE tag_code = ?;", (tag_code,)
        ).fetchone() is not None:
            next_num += 1
            tag_code = f"BTL-{next_num:04d}"

        cursor = conn.execute(
            """
            INSERT INTO open_bottle_tags (tag_code, sku_id, remaining_ml, opened_at, status)
            VALUES (?, ?, ?, ?, 'open');
            """,
            (tag_code, sku_id, size_ml, now),
        )
        tag_id = int(cursor.lastrowid)

        audit_note = f"Opened tagged bottle {tag_code}" + (f" ({note})" if note else "")
        conn.execute(
            """
            INSERT INTO stock_audit_log (
                logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
                sealed_after, open_ml_after, actor_id, note
            )
            VALUES (?, ?, 'open_tagged_bottle', -1, 0, ?, ?, ?, ?);
            """,
            (now, sku_id, new_sealed, current_open_ml, actor.user_id, audit_note),
        )

    return {
        "id": tag_id,
        "tag_code": tag_code,
        "sku_id": sku_id,
        "remaining_ml": size_ml,
        "status": "open",
        "sealed_bottles_after": new_sealed,
    }


def record_sale(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    sku_id: int,
    pour_ml: int,
    quantity: int = 1,
    payment_mode: str = "cash",
    customer_name: str | None = None,
    tag_code: str | None = None,
    bill_no: str | None = None,
) -> dict[str, Any]:
    """Record a sale atomically, deducting stock, crediting ledger, and writing audit log."""
    actor = require_authenticated(session)
    _require_exact_int(pour_ml, "pour_ml", minimum=1)
    _require_exact_int(quantity, "quantity", minimum=1)
    if payment_mode not in VALID_PAYMENT_MODES:
        raise ValueError(
            f"Invalid payment_mode {payment_mode!r}; must be one of {sorted(VALID_PAYMENT_MODES)}."
        )

    needed_ml = pour_ml * quantity
    sold_at = utc_now_iso()

    with atomic_transaction(conn):
        sku_row = conn.execute(
            """
            SELECT id, brand_name, size_ml, bottles_per_case,
                   sealed_bottles, open_ml, is_active
            FROM skus
            WHERE id = ?;
            """,
            (sku_id,),
        ).fetchone()
        if sku_row is None or not sku_row["is_active"]:
            raise SkuNotFoundError(f"Active SKU id={sku_id} not found.")

        size_ml = int(sku_row["size_ml"])
        current_sealed = int(sku_row["sealed_bottles"])
        current_open_ml = int(sku_row["open_ml"])
        brand_name = str(sku_row["brand_name"])

        price_row = get_active_price(conn, sku_id, pour_ml, at_timestamp=sold_at)
        if price_row is None:
            raise PriceNotFoundError(
                f"No active selling price configured for SKU id={sku_id}, pour_ml={pour_ml}."
            )

        unit_price = float(price_row["selling_price"])
        total_amount = round(unit_price * quantity, 2)

        tag_remaining_after: int | None = None

        if tag_code is not None:
            # Case A: Pour directly from a specific tagged open bottle
            cleaned_tag = tag_code.strip()
            tag_row = conn.execute(
                "SELECT * FROM open_bottle_tags WHERE tag_code = ?;",
                (cleaned_tag,),
            ).fetchone()
            if tag_row is None:
                raise TagNotFoundError(f"Open bottle tag {cleaned_tag!r} not found.")
            if int(tag_row["sku_id"]) != sku_id:
                raise InventoryError(
                    f"Tag {cleaned_tag!r} belongs to SKU id={tag_row['sku_id']}, not SKU id={sku_id}."
                )
            tag_remaining = int(tag_row["remaining_ml"])
            if tag_row["status"] != "open" or tag_remaining < needed_ml:
                raise InsufficientStockError(
                    f"Tag {cleaned_tag!r} has only {tag_remaining} ml remaining (needed {needed_ml} ml)."
                )

            tag_remaining_after = tag_remaining - needed_ml
            new_status = "empty" if tag_remaining_after == 0 else "open"
            closed_at = sold_at if tag_remaining_after == 0 else None

            conn.execute(
                """
                UPDATE open_bottle_tags
                SET remaining_ml = ?, status = ?, closed_at = COALESCE(?, closed_at)
                WHERE tag_code = ?;
                """,
                (tag_remaining_after, new_status, closed_at, cleaned_tag),
            )

            sealed_delta = 0
            open_ml_delta = 0
            sealed_after = current_sealed
            open_ml_after = current_open_ml
            action_type = "sale_tagged"
            audit_note = (
                f"Sold {pour_ml}ml x {quantity} ({needed_ml}ml) from tag {cleaned_tag}; "
                f"tag remaining: {tag_remaining_after}ml"
            )
            stored_tag_code: str | None = cleaned_tag

        elif pour_ml == size_ml:
            # Case B: Full sealed bottle sale — never touches open_ml
            if current_sealed < quantity:
                raise InsufficientStockError(
                    f"Insufficient sealed bottles for {brand_name} ({size_ml}ml): "
                    f"have {current_sealed}, need {quantity}."
                )

            sealed_after = current_sealed - quantity
            open_ml_after = current_open_ml
            sealed_delta = -quantity
            open_ml_delta = 0

            conn.execute(
                "UPDATE skus SET sealed_bottles = ? WHERE id = ?;",
                (sealed_after, sku_id),
            )
            action_type = "sale_sealed"
            audit_note = f"Sold {quantity} full sealed bottle(s) ({size_ml}ml each)"
            stored_tag_code = None

        else:
            # Case C: Partial / peg pour without tag
            total_available_ml = (current_sealed * size_ml) + current_open_ml
            if total_available_ml < needed_ml:
                raise InsufficientStockError(
                    f"Insufficient stock for {brand_name} ({size_ml}ml): "
                    f"available {total_available_ml} ml, needed {needed_ml} ml."
                )

            if current_open_ml >= needed_ml:
                bottles_opened = 0
            else:
                deficit_ml = needed_ml - current_open_ml
                bottles_opened = (deficit_ml + size_ml - 1) // size_ml

            sealed_after = current_sealed - bottles_opened
            open_ml_after = current_open_ml + (bottles_opened * size_ml) - needed_ml
            sealed_delta = -bottles_opened
            open_ml_delta = open_ml_after - current_open_ml

            conn.execute(
                "UPDATE skus SET sealed_bottles = ?, open_ml = ? WHERE id = ?;",
                (sealed_after, open_ml_after, sku_id),
            )
            action_type = "sale_pour"
            audit_note = (
                f"Sold {pour_ml}ml x {quantity} ({needed_ml}ml); "
                f"opened {bottles_opened} sealed bottle(s)"
            )
            stored_tag_code = None

        sale_cursor = conn.execute(
            """
            INSERT INTO sales (
                bill_no, sold_at, sku_id, tag_code, pour_ml, quantity,
                unit_price, total_amount, payment_mode, customer_name, cashier_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                bill_no,
                sold_at,
                sku_id,
                stored_tag_code,
                pour_ml,
                quantity,
                unit_price,
                total_amount,
                payment_mode,
                customer_name,
                actor.user_id,
            ),
        )
        sale_id = int(sale_cursor.lastrowid)

        ledger_desc = f"Sale #{sale_id}: {brand_name} {pour_ml}ml x {quantity}"
        if stored_tag_code:
            ledger_desc += f" [Tag {stored_tag_code}]"
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_date, entry_type, category, payment_mode,
                amount, description, reference_id, created_by
            )
            VALUES (?, 'credit', 'sale', ?, ?, ?, ?, ?);
            """,
            (
                sold_at,
                payment_mode,
                total_amount,
                ledger_desc,
                f"sale:{sale_id}",
                actor.user_id,
            ),
        )

        conn.execute(
            """
            INSERT INTO stock_audit_log (
                logged_at, sku_id, action_type, sealed_delta, open_ml_delta,
                sealed_after, open_ml_after, actor_id, note
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                sold_at,
                sku_id,
                action_type,
                sealed_delta,
                open_ml_delta,
                sealed_after,
                open_ml_after,
                actor.user_id,
                f"Sale #{sale_id}: {audit_note}",
            ),
        )

    return {
        "sale_id": sale_id,
        "bill_no": bill_no,
        "sold_at": sold_at,
        "sku_id": sku_id,
        "tag_code": stored_tag_code,
        "pour_ml": pour_ml,
        "quantity": quantity,
        "unit_price": unit_price,
        "total_amount": total_amount,
        "payment_mode": payment_mode,
        "sealed_bottles_after": sealed_after,
        "open_ml_after": open_ml_after,
        "tag_remaining_ml": tag_remaining_after,
    }
