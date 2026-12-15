"""Comprehensive Phase 1 test suite for BREW v2 (isolated temp SQLite databases)."""

from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path

import pytest

from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    AuthSession,
    PermissionDeniedError,
    authenticate,
    ensure_default_users,
    hash_password,
    require_admin,
    require_authenticated,
    verify_password,
)
from core.db import backup_db, get_connection, init_db
from core.inventory_engine import (
    KSBCL_DEFAULT_BOTTLES_PER_CASE,
    InsufficientStockError,
    PriceNotFoundError,
    add_sku,
    add_stock,
    find_sku_by_barcode,
    format_stock_display,
    get_active_price,
    get_sku,
    open_tagged_bottle,
    record_sale,
    search_skus,
    set_price,
)
from core.paths import (
    ENV_DATA_DIR,
    get_backups_dir,
    get_data_dir,
    get_db_path,
    get_exports_dir,
    get_models_dir,
)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect BREW_DATA_DIR into pytest's temporary directory."""
    data_root = tmp_path / "brew_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    return data_root


@pytest.fixture()
def db_ctx(isolated_env: Path):
    """Initialize a fresh temporary SQLite DB with default admin and cashier sessions."""
    db_file = init_db()
    conn = get_connection(db_file)
    try:
        created = ensure_default_users(conn)
        assert created is True
        admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
        cashier = authenticate(conn, DEFAULT_CASHIER_USERNAME, DEFAULT_CASHIER_PASSWORD)
        assert admin is not None and admin.role == "admin"
        assert cashier is not None and cashier.role == "cashier"
        yield conn, admin, cashier, db_file
    finally:
        conn.close()


def test_paths_override_and_auto_creation(isolated_env: Path) -> None:
    """Paths helper uses BREW_DATA_DIR override and auto-creates required folders."""
    assert get_data_dir() == isolated_env.resolve()
    assert get_db_path() == isolated_env.resolve() / "brew.db"
    assert get_backups_dir().is_dir()
    assert get_exports_dir().is_dir()
    assert get_models_dir().is_dir()


def test_schema_pragmas_tables_and_views(db_ctx) -> None:
    """Verify PRAGMAs, all 11 tables, and all 4 read-only analytics views exist."""
    conn, _admin, _cashier, _db_file = db_ctx

    fk_enabled = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
    journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    busy_timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
    assert fk_enabled == 1
    assert str(journal_mode).lower() == "wal"
    assert busy_timeout == 5000

    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
        ).fetchall()
    }
    expected_tables = {
        "users",
        "skus",
        "price_history",
        "open_bottle_tags",
        "ksbcl_invoices",
        "ksbcl_invoice_items",
        "sales",
        "ledger_entries",
        "consumables",
        "consumable_logs",
        "stock_audit_log",
    }
    assert expected_tables.issubset(tables)

    views = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'view';"
        ).fetchall()
    }
    expected_views = {
        "v_sku_stock_summary",
        "v_daily_sales_summary",
        "v_hourly_sales_heatmap",
        "v_monthly_brand_sales",
    }
    assert expected_views.issubset(views)


def test_1_auth_default_users_bcrypt_and_rbac(db_ctx) -> None:
    """Scenario 1: Default users, bcrypt login success/failure, and cashier RBAC blocks."""
    conn, admin, cashier, _db_file = db_ctx

    # ensure_default_users is idempotent once users exist
    assert ensure_default_users(conn) is False

    # bcrypt hash/verify round-trip
    pw_hash = hash_password("Secret#2026")
    assert pw_hash.startswith("$2")
    assert verify_password("Secret#2026", pw_hash) is True
    assert verify_password("wrong", pw_hash) is False

    # Failed login attempts return None
    assert authenticate(conn, DEFAULT_ADMIN_USERNAME, "wrong-pass") is None
    assert authenticate(conn, "nonexistent", DEFAULT_ADMIN_PASSWORD) is None

    # Auth guards
    assert require_authenticated(cashier) == cashier
    assert require_admin(admin) == admin
    with pytest.raises(PermissionDeniedError):
        require_authenticated(None)
    with pytest.raises(PermissionDeniedError):
        require_admin(cashier)

    # Admin creates SKU; cashier blocked from adding SKU, setting prices, or adding stock
    sku_id = add_sku(
        conn,
        admin,
        brand_name="McDowell's No.1 Luxury Whisky",
        size_ml=750,
        category="Whisky",
        barcode="8901234567890",
        ksbcl_code="KSBCL-001",
    )
    assert find_sku_by_barcode(conn, "8901234567890")["id"] == sku_id
    assert len(search_skus(conn, "McDowell", category="Whisky")) == 1

    with pytest.raises(PermissionDeniedError):
        add_sku(conn, cashier, brand_name="Unauthorized Brand", size_ml=750, category="Whisky")

    with pytest.raises(PermissionDeniedError):
        set_price(conn, cashier, sku_id, pour_ml=180, selling_price=250.0)

    with pytest.raises(PermissionDeniedError):
        add_stock(conn, cashier, sku_id, cases=1, loose_bottles=0)


def test_2_exact_case_rollover_preserves_open_ml(db_ctx) -> None:
    """Scenario 2: 24c+7b (295) + 20c+8b (+248) = 45 cases, 3 loose (543), open_ml=570 untouched."""
    conn, admin, _cashier, _db_file = db_ctx

    assert KSBCL_DEFAULT_BOTTLES_PER_CASE[750] == 12
    sku_id = add_sku(conn, admin, brand_name="Royal Challenge", size_ml=750, category="Whisky")

    # Seed existing stock: 24 cases + 8 loose, then sell 180ml so we have 24c+7b (295 sealed) + 570ml open
    add_stock(conn, admin, sku_id, cases=24, loose_bottles=8, note="Initial stock")
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=220.0)
    sale = record_sale(conn, admin, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    assert sale["sealed_bottles_after"] == 295
    assert sale["open_ml_after"] == 570

    # Incoming stock: 20 cases + 8 loose bottles (+248)
    updated = add_stock(conn, admin, sku_id, cases=20, loose_bottles=8, note="KSBCL delivery")
    assert updated == {
        "cases": 45,
        "loose_bottles": 3,
        "total_sealed_bottles": 543,
        "open_ml": 570,
    }

    formatted = format_stock_display(
        sealed_bottles=updated["total_sealed_bottles"],
        bottles_per_case=12,
        open_ml=updated["open_ml"],
    )
    assert formatted["display"] == "45 Cases, 3 Btls + 570 ml Open"

    # Reject float stock inputs strictly
    with pytest.raises(TypeError):
        add_stock(conn, admin, sku_id, cases=1.5)  # type: ignore[arg-type]

    # Check analytics view matches exact integers
    view_row = conn.execute(
        "SELECT * FROM v_sku_stock_summary WHERE sku_id = ?;", (sku_id,)
    ).fetchone()
    assert view_row["sealed_cases"] == 45
    assert view_row["loose_bottles"] == 3
    assert view_row["sealed_bottles"] == 543
    assert view_row["open_ml"] == 570


def test_3_partial_bottle_peg_math_and_full_bottle_isolation(db_ctx) -> None:
    """Scenario 3: 180ml -> 570ml open; +180ml -> 390ml; +450ml -> opens 1 more, leaves 690ml."""
    conn, admin, cashier, _db_file = db_ctx

    sku_id = add_sku(conn, admin, brand_name="Blenders Pride", size_ml=750, category="Whisky")
    add_stock(conn, admin, sku_id, cases=0, loose_bottles=5, note="Opening bar stock")
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=320.0)
    set_price(conn, admin, sku_id, pour_ml=450, selling_price=780.0)
    set_price(conn, admin, sku_id, pour_ml=750, selling_price=1200.0)

    # 1. Sell 180 ml from fresh stock -> opens 1 bottle (sealed 5 -> 4), leaves 570 ml open
    s1 = record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    assert s1["sealed_bottles_after"] == 4
    assert s1["open_ml_after"] == 570

    # 2. Sell another 180 ml -> uses existing open bottle (sealed stays 4), leaves 390 ml open
    s2 = record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1, payment_mode="upi")
    assert s2["sealed_bottles_after"] == 4
    assert s2["open_ml_after"] == 390

    # 3. Sell 450 ml -> opens 1 more sealed bottle (sealed 4 -> 3), 390 + 750 - 450 = 690 ml open
    s3 = record_sale(conn, cashier, sku_id, pour_ml=450, quantity=1, payment_mode="card")
    assert s3["sealed_bottles_after"] == 3
    assert s3["open_ml_after"] == 690

    # Extra check: full sealed bottle sale deducts sealed_bottles without touching open_ml (690)
    s4 = record_sale(conn, cashier, sku_id, pour_ml=750, quantity=1, payment_mode="cash")
    assert s4["sealed_bottles_after"] == 2
    assert s4["open_ml_after"] == 690

    # Verify ledger credits & audit entries created atomically for all 4 sales
    ledger_count = conn.execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE entry_type = 'credit' AND category = 'sale';"
    ).fetchone()[0]
    assert ledger_count == 4


def test_4_tagged_bottle_tracking_and_atomic_rollback(db_ctx) -> None:
    """Scenario 4: Tag BTL-0001 open -> pour 180ml leaves 570ml -> 600ml fails with 0 DB mutation."""
    conn, admin, cashier, _db_file = db_ctx

    sku_id = add_sku(conn, admin, brand_name="Jameson Irish Whiskey", size_ml=750, category="Whisky")
    add_stock(conn, admin, sku_id, cases=0, loose_bottles=3, note="Premium bar stock")
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=650.0)
    set_price(conn, admin, sku_id, pour_ml=600, selling_price=2100.0)
    set_price(conn, admin, sku_id, pour_ml=570, selling_price=1950.0)

    # Open tagged bottle -> BTL-0001 with 750ml, sealed goes 3 -> 2
    tag = open_tagged_bottle(conn, cashier, sku_id, note="Table 4 bottle")
    assert tag["tag_code"] == "BTL-0001"
    assert tag["remaining_ml"] == 750
    assert tag["status"] == "open"
    assert tag["sealed_bottles_after"] == 2

    # Pour 180 ml from BTL-0001 -> 570 ml remaining
    sale = record_sale(
        conn,
        cashier,
        sku_id,
        pour_ml=180,
        quantity=1,
        payment_mode="cash",
        tag_code="BTL-0001",
        bill_no="BILL-1001",
    )
    assert sale["tag_remaining_ml"] == 570
    assert sale["sealed_bottles_after"] == 2
    assert sale["open_ml_after"] == 0

    # Capture DB counts before attempting an invalid 600 ml pour
    sales_before = conn.execute("SELECT COUNT(*) FROM sales;").fetchone()[0]
    ledger_before = conn.execute("SELECT COUNT(*) FROM ledger_entries;").fetchone()[0]
    audit_before = conn.execute("SELECT COUNT(*) FROM stock_audit_log;").fetchone()[0]

    with pytest.raises(InsufficientStockError):
        record_sale(
            conn,
            cashier,
            sku_id,
            pour_ml=600,
            quantity=1,
            payment_mode="cash",
            tag_code="BTL-0001",
        )

    # Verify zero DB mutation after rollback
    tag_row = conn.execute(
        "SELECT remaining_ml, status, closed_at FROM open_bottle_tags WHERE tag_code = 'BTL-0001';"
    ).fetchone()
    assert tag_row["remaining_ml"] == 570
    assert tag_row["status"] == "open"
    assert tag_row["closed_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM sales;").fetchone()[0] == sales_before
    assert conn.execute("SELECT COUNT(*) FROM ledger_entries;").fetchone()[0] == ledger_before
    assert conn.execute("SELECT COUNT(*) FROM stock_audit_log;").fetchone()[0] == audit_before

    # Pouring exact remaining 570 ml closes the tag cleanly to 'empty'
    closing_sale = record_sale(
        conn,
        cashier,
        sku_id,
        pour_ml=570,
        quantity=1,
        payment_mode="upi",
        tag_code="BTL-0001",
    )
    assert closing_sale["tag_remaining_ml"] == 0
    closed_row = conn.execute(
        "SELECT remaining_ml, status, closed_at FROM open_bottle_tags WHERE tag_code = 'BTL-0001';"
    ).fetchone()
    assert closed_row["remaining_ml"] == 0
    assert closed_row["status"] == "empty"
    assert closed_row["closed_at"] is not None


def test_5_versioned_pricing_preserves_historical_revenue(db_ctx) -> None:
    """Scenario 5: Sale at ₹250, admin updates price to ₹280, new sale uses ₹280, old stays ₹250."""
    conn, admin, cashier, _db_file = db_ctx

    sku_id = add_sku(conn, admin, brand_name="Old Monk Rum", size_ml=750, category="Rum")
    add_stock(conn, admin, sku_id, cases=1, loose_bottles=0)

    # Without a price configured, selling raises PriceNotFoundError
    with pytest.raises(PriceNotFoundError):
        record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1)

    # Set initial price ₹250 and record sale #1
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=250.0, cost_price=140.0)
    sale1 = record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    assert sale1["unit_price"] == 250.0
    assert sale1["total_amount"] == 250.0

    # Admin updates price to ₹280 (appends new row; never overwrites history)
    set_price(conn, admin, sku_id, pour_ml=180, selling_price=280.0, cost_price=150.0)
    history_rows = conn.execute(
        "SELECT selling_price FROM price_history WHERE sku_id = ? AND pour_ml = ? ORDER BY id ASC;",
        (sku_id, 180),
    ).fetchall()
    assert [r["selling_price"] for r in history_rows] == [250.0, 280.0]

    # Record sale #2 -> uses ₹280
    sale2 = record_sale(conn, cashier, sku_id, pour_ml=180, quantity=1, payment_mode="upi")
    assert sale2["unit_price"] == 280.0
    assert sale2["total_amount"] == 280.0

    # Re-read both sales from DB to verify historical sale #1 is still ₹250
    saved_sales = conn.execute(
        "SELECT id, unit_price, total_amount FROM sales WHERE sku_id = ? ORDER BY id ASC;",
        (sku_id,),
    ).fetchall()
    assert len(saved_sales) == 2
    assert saved_sales[0]["unit_price"] == 250.0
    assert saved_sales[0]["total_amount"] == 250.0
    assert saved_sales[1]["unit_price"] == 280.0
    assert saved_sales[1]["total_amount"] == 280.0

    # Historical lookup via at_timestamp returns ₹250
    hist_price = get_active_price(conn, sku_id, 180, at_timestamp=sale1["sold_at"])
    assert hist_price is not None and hist_price["selling_price"] == 250.0

    # Analytics views compute accurate total revenue (250 + 280 = 530)
    daily_row = conn.execute("SELECT * FROM v_daily_sales_summary;").fetchone()
    assert daily_row["total_revenue"] == 530.0
    assert daily_row["cash_revenue"] == 250.0
    assert daily_row["upi_revenue"] == 280.0

    monthly_row = conn.execute("SELECT * FROM v_monthly_brand_sales;").fetchone()
    assert monthly_row["brand_name"] == "Old Monk Rum"
    assert monthly_row["total_revenue"] == 530.0

    heatmap_row = conn.execute("SELECT * FROM v_hourly_sales_heatmap;").fetchone()
    assert heatmap_row["transaction_count"] == 2
    assert 0 <= heatmap_row["day_of_week"] <= 6
    assert 0 <= heatmap_row["hour_of_day"] <= 23


def test_6_backup_db_creates_valid_readable_sqlite_file(db_ctx) -> None:
    """Scenario 6: backup_db() produces a valid, readable SQLite backup containing live data."""
    conn, admin, cashier, db_file = db_ctx

    sku_id = add_sku(conn, admin, brand_name="Kingfisher Strong", size_ml=650, category="Beer")
    add_stock(conn, admin, sku_id, cases=2, loose_bottles=4)
    set_price(conn, admin, sku_id, pour_ml=650, selling_price=220.0)
    record_sale(conn, cashier, sku_id, pour_ml=650, quantity=2, payment_mode="cash")

    backup_path = backup_db(db_path=db_file)
    assert backup_path.exists()
    assert backup_path.parent == get_backups_dir()
    assert backup_path.stat().st_size > 0

    with closing(sqlite3.connect(str(backup_path))) as bconn:
        bconn.row_factory = sqlite3.Row
        integrity = bconn.execute("PRAGMA integrity_check;").fetchone()[0]
        assert integrity == "ok"

        sku_row = bconn.execute("SELECT brand_name, sealed_bottles FROM skus WHERE id = ?;", (sku_id,)).fetchone()
        assert sku_row["brand_name"] == "Kingfisher Strong"
        assert sku_row["sealed_bottles"] == (2 * 12 + 4) - 2

        sale_row = bconn.execute("SELECT total_amount FROM sales WHERE sku_id = ?;", (sku_id,)).fetchone()
        assert sale_row["total_amount"] == 440.0
