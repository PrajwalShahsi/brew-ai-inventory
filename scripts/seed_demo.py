"""Seed a fresh local SQLite database with realistic synthetic bar inventory and sales data.

Designed so anyone cloning the repository can explore billing, integer-ml rollover,
tagged open bottles, shift reconciliation, reports, and the local Text-to-SQL AI
copilot immediately without any real business data.

Usage:
    python scripts/seed_demo.py                 # Seed default data/brew.db (if empty)
    python scripts/seed_demo.py --reset         # Recreate default data/brew.db from scratch
    python scripts/seed_demo.py --db ./demo.db  # Seed a specific SQLite file path
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys

# Ensure project root is importable when run as `python scripts/seed_demo.py`
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    authenticate,
    ensure_default_users,
)
from core.db import atomic_transaction, get_connection, init_db
from core.inventory_engine import (
    add_sku,
    add_stock,
    format_stock_display,
    get_sku,
    open_tagged_bottle,
    record_sale,
    set_price,
)
from core.ledger_engine import add_consumable, add_ledger_entry, adjust_consumable
from core.paths import get_db_path
from core.returns_engine import replace_sale, void_sale
from core.shift_engine import get_active_shift, open_shift

SYNTHETIC_SKUS: tuple[dict[str, object], ...] = (
    {
        "key": "highland_750",
        "ksbcl_code": "SYN-W750-01",
        "barcode": "8909990000011",
        "category": "Whisky",
        "brand_name": "Highland Reserve Blended Whisky",
        "size_ml": 750,
        "cases": 4,
        "loose": 3,
        "prices": {30: 75.0, 60: 140.0, 90: 205.0, 180: 390.0, 375: 750.0, 750: 1420.0},
    },
    {
        "key": "crown_750",
        "ksbcl_code": "SYN-W750-02",
        "barcode": "8909990000028",
        "category": "Whisky",
        "brand_name": "Crown Oak Classic Whisky",
        "size_ml": 750,
        "cases": 3,
        "loose": 6,
        "prices": {30: 60.0, 60: 115.0, 90: 165.0, 180: 310.0, 375: 600.0, 750: 1150.0},
    },
    {
        "key": "amber_brandy_750",
        "ksbcl_code": "SYN-B750-03",
        "barcode": "8909990000035",
        "category": "Brandy",
        "brand_name": "Amber Crest VSOP Brandy",
        "size_ml": 750,
        "cases": 2,
        "loose": 4,
        "prices": {30: 65.0, 60: 125.0, 90: 180.0, 180: 340.0, 375: 660.0, 750: 1260.0},
    },
    {
        "key": "coastal_wine_750",
        "ksbcl_code": "SYN-WN750-04",
        "barcode": "8909990000042",
        "category": "Wine",
        "brand_name": "Coastal Valley Red Wine",
        "size_ml": 750,
        "cases": 2,
        "loose": 0,
        "prices": {90: 140.0, 180: 270.0, 375: 500.0, 750: 950.0},
    },
    {
        "key": "harbor_rum_180",
        "ksbcl_code": "SYN-R180-05",
        "barcode": "8909990000059",
        "category": "Rum",
        "brand_name": "Old Harbor Dark Rum",
        "size_ml": 180,
        "cases": 2,
        "loose": 10,
        "prices": {90: 85.0, 180: 160.0},
    },
    {
        "key": "highland_180",
        "ksbcl_code": "SYN-W180-06",
        "barcode": "8909990000066",
        "category": "Whisky",
        "brand_name": "Highland Reserve Blended Whisky",
        "size_ml": 180,
        "cases": 2,
        "loose": 8,
        "prices": {90: 110.0, 180: 210.0},
    },
    {
        "key": "arctic_vodka_180",
        "ksbcl_code": "SYN-V180-07",
        "barcode": "8909990000073",
        "category": "Vodka",
        "brand_name": "Arctic Frost Pure Vodka",
        "size_ml": 180,
        "cases": 1,
        "loose": 12,
        "prices": {90: 100.0, 180: 190.0},
    },
    {
        "key": "harbor_rum_90",
        "ksbcl_code": "SYN-R090-08",
        "barcode": "8909990000080",
        "category": "Rum",
        "brand_name": "Old Harbor Dark Rum",
        "size_ml": 90,
        "cases": 1,
        "loose": 14,
        "prices": {90: 85.0},
    },
    {
        "key": "golden_lager_650",
        "ksbcl_code": "SYN-BR650-09",
        "barcode": "8909990000097",
        "category": "Beer",
        "brand_name": "Golden Crest Strong Lager",
        "size_ml": 650,
        "cases": 8,
        "loose": 4,
        "prices": {650: 190.0},
    },
    {
        "key": "silver_pils_650",
        "ksbcl_code": "SYN-BR650-10",
        "barcode": "8909990000103",
        "category": "Beer",
        "brand_name": "Silver Peak Premium Lager",
        "size_ml": 650,
        "cases": 6,
        "loose": 0,
        "prices": {650: 210.0},
    },
    {
        "key": "golden_can_500",
        "ksbcl_code": "SYN-BR500-11",
        "barcode": "8909990000110",
        "category": "Beer",
        "brand_name": "Golden Crest Draft Can",
        "size_ml": 500,
        "cases": 4,
        "loose": 6,
        "prices": {500: 175.0},
    },
    {
        "key": "citrus_gin_375",
        "ksbcl_code": "SYN-G375-12",
        "barcode": "8909990000127",
        "category": "Gin",
        "brand_name": "Botanical Citrus Dry Gin",
        "size_ml": 375,
        "cases": 1,
        "loose": 4,
        "prices": {60: 145.0, 180: 380.0, 375: 720.0},
    },
)


def _set_sale_timestamp(
    conn: sqlite3.Connection,
    sale_id: int,
    day_iso: str,
    hour: int,
    minute: int,
) -> None:
    ts = f"{day_iso}T{hour:02d}:{minute:02d}:00.000000Z"
    with atomic_transaction(conn):
        conn.execute("UPDATE sales SET sold_at = ? WHERE id = ?;", (ts, int(sale_id)))


def seed_demo_database(db_path: Path, *, reset: bool = False) -> dict[str, object]:
    """Populate `db_path` with synthetic SKUs, stock, prices, shifts, sales, and ledger entries."""
    db_path = db_path.expanduser().resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if reset:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{db_path}{suffix}")
            if target.exists():
                target.unlink()

    init_db(db_path)

    with closing(get_connection(db_path)) as conn:
        ensure_default_users(conn)
        existing_skus = int(conn.execute("SELECT COUNT(*) FROM skus;").fetchone()[0])
        if existing_skus > 0:
            raise RuntimeError(
                f"Database already contains {existing_skus} SKU(s) at {db_path}. "
                "Pass --reset to recreate it or --db <new_path> to seed an isolated file."
            )

        admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
        cashier = authenticate(conn, DEFAULT_CASHIER_USERNAME, DEFAULT_CASHIER_PASSWORD)
        if admin is None or cashier is None:
            raise RuntimeError("Failed to authenticate default admin/cashier accounts.")

        sku_ids: dict[str, int] = {}
        for item in SYNTHETIC_SKUS:
            sku_id = add_sku(
                conn,
                admin,
                brand_name=str(item["brand_name"]),
                size_ml=int(item["size_ml"]),
                category=str(item["category"]),
                ksbcl_code=str(item["ksbcl_code"]),
                barcode=str(item["barcode"]),
            )
            add_stock(
                conn,
                admin,
                sku_id,
                cases=int(item["cases"]),
                loose_bottles=int(item["loose"]),
                note="Synthetic demo opening stock",
            )
            prices: dict[int, float] = item["prices"]  # type: ignore[assignment]
            for pour_ml, selling_price in prices.items():
                set_price(conn, admin, sku_id, pour_ml=pour_ml, selling_price=selling_price)
            sku_ids[str(item["key"])] = sku_id

        # Open a cashier shift backdated to 08:00 UTC today so evening rush sales fall inside it
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        shift = get_active_shift(conn, cashier.user_id)
        if shift is None:
            shift = open_shift(conn, cashier, opening_cash=5000.0)
            with atomic_transaction(conn):
                conn.execute(
                    "UPDATE cashier_shifts SET opened_at = ? WHERE id = ?;",
                    (f"{today_utc}T08:00:00.000000Z", int(shift["id"])),
                )

        # 1. Sealed bottle sales across bar hours and payment modes
        sealed_sales: tuple[tuple[str, int, int, str, str | None, int, int], ...] = (
            ("golden_lager_650", 650, 2, "cash", None, 14, 15),
            ("golden_can_500", 500, 3, "upi", None, 16, 40),
            ("silver_pils_650", 650, 4, "upi", None, 19, 10),
            ("harbor_rum_180", 180, 3, "cash", None, 19, 45),
            ("arctic_vodka_180", 180, 2, "card", None, 20, 15),
            ("highland_180", 180, 3, "upi", None, 20, 35),
            ("harbor_rum_90", 90, 4, "cash", None, 21, 5),
            ("silver_pils_650", 650, 2, "credit", "Table 7 Tab", 21, 30),
            ("coastal_wine_750", 750, 1, "card", None, 21, 55),
        )
        for key, pour_ml, qty, mode, cust, hr, mn in sealed_sales:
            res = record_sale(
                conn,
                cashier,
                sku_ids[key],
                pour_ml=pour_ml,
                quantity=qty,
                payment_mode=mode,
                customer_name=cust,
            )
            _set_sale_timestamp(conn, int(res["sale_id"]), today_utc, hr, mn)

        # 2. Versioned price update proof on Golden Crest Strong Lager (190 -> 200)
        lager_id = sku_ids["golden_lager_650"]
        s_before = record_sale(conn, cashier, lager_id, pour_ml=650, quantity=2, payment_mode="upi")
        _set_sale_timestamp(conn, int(s_before["sale_id"]), today_utc, 18, 20)
        set_price(conn, admin, lager_id, pour_ml=650, selling_price=200.0)
        s_after = record_sale(conn, cashier, lager_id, pour_ml=650, quantity=2, payment_mode="cash")
        _set_sale_timestamp(conn, int(s_after["sale_id"]), today_utc, 20, 50)

        # 3. Partial-bottle peg pours (demonstrating exact integer-ml rollover)
        for key, pours in (
            ("highland_750", ((180, 19, 30), (60, 20, 10), (90, 21, 0))),
            ("crown_750", ((180, 20, 20), (60, 21, 15))),
            ("amber_brandy_750", ((90, 20, 40), (90, 21, 45))),
        ):
            for pour_ml, hr, mn in pours:
                res = record_sale(
                    conn,
                    cashier,
                    sku_ids[key],
                    pour_ml=pour_ml,
                    quantity=1,
                    payment_mode="upi",
                )
                _set_sale_timestamp(conn, int(res["sale_id"]), today_utc, hr, mn)

        # 4. Tagged open bottles (BTL-0001 and BTL-0002)
        tag_1 = open_tagged_bottle(conn, cashier, sku_ids["highland_750"])
        s_tag1 = record_sale(
            conn,
            cashier,
            sku_ids["highland_750"],
            pour_ml=180,
            quantity=1,
            payment_mode="card",
            tag_code=tag_1["tag_code"],
        )
        _set_sale_timestamp(conn, int(s_tag1["sale_id"]), today_utc, 20, 5)

        tag_2 = open_tagged_bottle(conn, cashier, sku_ids["citrus_gin_375"])
        s_tag2 = record_sale(
            conn,
            cashier,
            sku_ids["citrus_gin_375"],
            pour_ml=60,
            quantity=1,
            payment_mode="upi",
            tag_code=tag_2["tag_code"],
        )
        _set_sale_timestamp(conn, int(s_tag2["sale_id"]), today_utc, 21, 20)

        # 5. Returns & audit trail (within live 5-minute grace window)
        mis_scan = record_sale(conn, cashier, sku_ids["crown_750"], pour_ml=90, quantity=1, payment_mode="cash")
        void_sale(conn, cashier, int(mis_scan["sale_id"]), reason="Mis-scan", restock=True)

        swap_orig = record_sale(
            conn, cashier, sku_ids["harbor_rum_180"], pour_ml=180, quantity=1, payment_mode="cash"
        )
        replace_sale(
            conn,
            cashier,
            int(swap_orig["sale_id"]),
            new_sku_id=sku_ids["highland_180"],
            new_pour_ml=180,
            new_quantity=1,
            new_payment_mode="cash",
            reason="Customer Changed Mind",
            restock_original=True,
        )

        broken_btl = record_sale(conn, cashier, lager_id, pour_ml=650, quantity=1, payment_mode="cash")
        void_sale(conn, cashier, int(broken_btl["sale_id"]), reason="Damaged / Spoiled", restock=False)

        # 6. Consumables and operating ledger expenses
        water_id = add_consumable(conn, admin, name="Mineral Water 1L", unit="bottles", initial_qty=100, unit_price=25.0)
        soda_id = add_consumable(conn, admin, name="Club Soda 750ml", unit="bottles", initial_qty=60, unit_price=30.0)
        add_consumable(conn, admin, name="Ice Bags", unit="bags", initial_qty=20, unit_price=60.0)
        adjust_consumable(conn, cashier, water_id, qty_delta=-14, reason="Counter water sales", amount=350.0)
        adjust_consumable(conn, cashier, soda_id, qty_delta=-10, reason="Counter soda sales", amount=300.0)

        add_ledger_entry(
            conn,
            admin,
            entry_type="debit",
            category="Utilities",
            amount=1800.0,
            payment_mode="bank",
            description="Synthetic monthly electricity and generator fuel",
        )
        add_ledger_entry(
            conn,
            admin,
            entry_type="debit",
            category="Glassware & Ice",
            amount=600.0,
            payment_mode="cash",
            description="Synthetic replacement glassware and ice delivery",
        )

        active_sales_row = conn.execute(
            "SELECT COUNT(*) AS cnt, ROUND(COALESCE(SUM(total_amount), 0), 2) AS rev "
            "FROM sales WHERE status = 'active';"
        ).fetchone()
        reversals_cnt = int(
            conn.execute("SELECT COUNT(*) FROM sales WHERE status != 'active';").fetchone()[0]
        )
        highland_after = get_sku(conn, sku_ids["highland_750"])

        return {
            "db_path": str(db_path),
            "sku_count": len(sku_ids),
            "active_sales": int(active_sales_row["cnt"]),
            "active_revenue": float(active_sales_row["rev"]),
            "reversals": reversals_cnt,
            "open_tags": [tag_1["tag_code"], tag_2["tag_code"]],
            "sample_stock": format_stock_display(
                int(highland_after["sealed_bottles"]),
                int(highland_after["bottles_per_case"]),
                int(highland_after["open_ml"]),
            )["display"],
        }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Seed a fresh local SQLite DB with synthetic bar inventory and sales data."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Target SQLite path (defaults to get_db_path() -> data/brew.db or $BREW_DATA_DIR/brew.db).",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete an existing database at the target path before seeding.",
    )
    args = parser.parse_args(argv)
    target_db = args.db if args.db is not None else get_db_path()

    try:
        summary = seed_demo_database(target_db, reset=args.reset)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Seeded synthetic demo database: {summary['db_path']}")
    print(
        f"  SKUs: {summary['sku_count']} | Active Sales: {summary['active_sales']} "
        f"| Active Revenue: ₹{summary['active_revenue']:,.2f} | Reversals: {summary['reversals']}"
    )
    print(f"  Tagged Open Bottles: {', '.join(summary['open_tags'])}")
    print(f"  Sample Rollover (Highland Reserve 750ml): {summary['sample_stock']}")
    print(
        f"  Default Accounts -> Admin: {DEFAULT_ADMIN_USERNAME} / {DEFAULT_ADMIN_PASSWORD} "
        f"| Cashier: {DEFAULT_CASHIER_USERNAME} / {DEFAULT_CASHIER_PASSWORD}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
