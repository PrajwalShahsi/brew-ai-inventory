"""SQLite connection management, complete schema initialization, views, and backup."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Iterator

from core.paths import get_backups_dir, get_db_path

DB_WRITE_LOCK = threading.RLock()
_TS_LOCK = threading.Lock()
_LAST_UTC_DT: datetime | None = None

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'cashier')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS skus (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ksbcl_code TEXT,
    barcode TEXT UNIQUE,
    category TEXT NOT NULL CHECK (
        category IN ('Whisky', 'Brandy', 'Rum', 'Vodka', 'Gin', 'Wine', 'Beer', 'Other')
    ),
    brand_name TEXT NOT NULL,
    size_ml INTEGER NOT NULL CHECK (size_ml > 0),
    bottles_per_case INTEGER NOT NULL CHECK (bottles_per_case > 0),
    empty_weight_g REAL CHECK (empty_weight_g IS NULL OR empty_weight_g >= 0),
    full_weight_g REAL CHECK (full_weight_g IS NULL OR full_weight_g >= 0),
    sealed_bottles INTEGER NOT NULL DEFAULT 0 CHECK (sealed_bottles >= 0),
    open_ml INTEGER NOT NULL DEFAULT 0 CHECK (open_ml >= 0 AND open_ml < size_ml),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(brand_name, size_ml)
);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id INTEGER NOT NULL REFERENCES skus(id),
    pour_ml INTEGER NOT NULL CHECK (pour_ml > 0),
    selling_price REAL NOT NULL CHECK (selling_price >= 0),
    cost_price REAL NOT NULL DEFAULT 0 CHECK (cost_price >= 0),
    effective_from TEXT NOT NULL,
    changed_by INTEGER NOT NULL REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_price_history_lookup
    ON price_history (sku_id, pour_ml, effective_from DESC, id DESC);

CREATE TABLE IF NOT EXISTS open_bottle_tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag_code TEXT NOT NULL UNIQUE,
    sku_id INTEGER NOT NULL REFERENCES skus(id),
    remaining_ml INTEGER NOT NULL CHECK (remaining_ml >= 0),
    opened_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    closed_at TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'empty'))
);

CREATE INDEX IF NOT EXISTS idx_open_bottle_tags_sku_status
    ON open_bottle_tags (sku_id, status);

CREATE TABLE IF NOT EXISTS ksbcl_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_no TEXT NOT NULL UNIQUE,
    invoice_date TEXT NOT NULL,
    permit_no TEXT,
    pdf_filename TEXT,
    total_amount REAL NOT NULL DEFAULT 0 CHECK (total_amount >= 0),
    tcs_amount REAL NOT NULL DEFAULT 0 CHECK (tcs_amount >= 0),
    status TEXT NOT NULL DEFAULT 'staged' CHECK (status IN ('staged', 'committed', 'cancelled')),
    uploaded_by INTEGER REFERENCES users(id),
    committed_at TEXT
);

CREATE TABLE IF NOT EXISTS ksbcl_invoice_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES ksbcl_invoices(id) ON DELETE CASCADE,
    sku_id INTEGER REFERENCES skus(id),
    raw_item_name TEXT NOT NULL,
    size_ml INTEGER NOT NULL CHECK (size_ml > 0),
    bottles_per_case INTEGER NOT NULL CHECK (bottles_per_case > 0),
    billed_cases INTEGER NOT NULL DEFAULT 0 CHECK (billed_cases >= 0),
    billed_loose_bottles INTEGER NOT NULL DEFAULT 0 CHECK (billed_loose_bottles >= 0),
    received_cases INTEGER NOT NULL DEFAULT 0 CHECK (received_cases >= 0),
    received_loose_bottles INTEGER NOT NULL DEFAULT 0 CHECK (received_loose_bottles >= 0),
    shortage_bottles INTEGER NOT NULL DEFAULT 0 CHECK (shortage_bottles >= 0),
    rate_per_case REAL NOT NULL DEFAULT 0 CHECK (rate_per_case >= 0),
    line_total REAL NOT NULL DEFAULT 0 CHECK (line_total >= 0),
    shortage_status TEXT NOT NULL DEFAULT 'none' CHECK (
        shortage_status IN ('none', 'pending_delivery', 'resolved', 'written_off')
    )
);

CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_no TEXT,
    sold_at TEXT NOT NULL,
    sku_id INTEGER NOT NULL REFERENCES skus(id),
    tag_code TEXT REFERENCES open_bottle_tags(tag_code),
    pour_ml INTEGER NOT NULL CHECK (pour_ml > 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0),
    total_amount REAL NOT NULL CHECK (total_amount >= 0),
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('cash', 'upi', 'card', 'credit')),
    customer_name TEXT,
    cashier_id INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided', 'replaced')),
    void_reason TEXT,
    restocked INTEGER NOT NULL DEFAULT 0,
    reversed_by INTEGER REFERENCES users(id),
    reversed_at TEXT,
    replaced_by_sale_id INTEGER REFERENCES sales(id)
);

CREATE INDEX IF NOT EXISTS idx_sales_sold_at
    ON sales (sold_at);

CREATE INDEX IF NOT EXISTS idx_sales_sku_id
    ON sales (sku_id);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date TEXT NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('credit', 'debit')),
    category TEXT NOT NULL,
    payment_mode TEXT,
    amount REAL NOT NULL CHECK (amount >= 0),
    description TEXT,
    reference_id TEXT,
    created_by INTEGER NOT NULL REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_ledger_entries_date
    ON ledger_entries (entry_date);

CREATE TABLE IF NOT EXISTS consumables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    unit TEXT NOT NULL,
    current_qty INTEGER NOT NULL DEFAULT 0 CHECK (current_qty >= 0),
    unit_price REAL NOT NULL DEFAULT 0 CHECK (unit_price >= 0),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS consumable_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consumable_id INTEGER NOT NULL REFERENCES consumables(id),
    logged_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    qty_delta INTEGER NOT NULL,
    reason TEXT,
    amount REAL NOT NULL DEFAULT 0,
    actor_id INTEGER NOT NULL REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS stock_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    sku_id INTEGER NOT NULL REFERENCES skus(id),
    action_type TEXT NOT NULL,
    sealed_delta INTEGER NOT NULL DEFAULT 0,
    open_ml_delta INTEGER NOT NULL DEFAULT 0,
    sealed_after INTEGER NOT NULL CHECK (sealed_after >= 0),
    open_ml_after INTEGER NOT NULL CHECK (open_ml_after >= 0),
    actor_id INTEGER NOT NULL REFERENCES users(id),
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_stock_audit_log_sku
    ON stock_audit_log (sku_id, logged_at);

CREATE TABLE IF NOT EXISTS cashier_shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cashier_id INTEGER NOT NULL REFERENCES users(id),
    opened_at TEXT NOT NULL,
    opening_cash REAL NOT NULL CHECK (opening_cash >= 0),
    closed_at TEXT,
    expected_cash REAL NOT NULL DEFAULT 0,
    actual_cash REAL,
    cash_variance REAL,
    upi_total REAL NOT NULL DEFAULT 0,
    card_total REAL NOT NULL DEFAULT 0,
    credit_total REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_cashier_shifts_cashier_status
    ON cashier_shifts (cashier_id, status);
"""

VIEWS_SQL = """
CREATE VIEW IF NOT EXISTS v_sku_stock_summary AS
SELECT
    s.id AS sku_id,
    s.ksbcl_code,
    s.barcode,
    s.category,
    s.brand_name,
    s.size_ml,
    s.bottles_per_case,
    s.sealed_bottles,
    (s.sealed_bottles / s.bottles_per_case) AS sealed_cases,
    (s.sealed_bottles % s.bottles_per_case) AS loose_bottles,
    s.open_ml,
    COALESCE(t.open_tag_count, 0) AS tagged_open_bottles,
    COALESCE(t.tagged_remaining_ml, 0) AS tagged_open_ml,
    (s.sealed_bottles * s.size_ml + s.open_ml + COALESCE(t.tagged_remaining_ml, 0)) AS total_available_ml,
    s.is_active
FROM skus s
LEFT JOIN (
    SELECT
        sku_id,
        COUNT(*) AS open_tag_count,
        SUM(remaining_ml) AS tagged_remaining_ml
    FROM open_bottle_tags
    WHERE status = 'open'
    GROUP BY sku_id
) t ON t.sku_id = s.id;

DROP VIEW IF EXISTS v_daily_sales_summary;
CREATE VIEW v_daily_sales_summary AS
SELECT
    substr(s.sold_at, 1, 10) AS sale_date,
    COUNT(*) AS transaction_count,
    SUM(s.quantity) AS total_units_sold,
    SUM(s.pour_ml * s.quantity) AS total_ml_sold,
    ROUND(SUM(s.total_amount), 2) AS total_revenue,
    ROUND(SUM(CASE WHEN s.payment_mode = 'cash' THEN s.total_amount ELSE 0 END), 2) AS cash_revenue,
    ROUND(SUM(CASE WHEN s.payment_mode = 'upi' THEN s.total_amount ELSE 0 END), 2) AS upi_revenue,
    ROUND(SUM(CASE WHEN s.payment_mode = 'card' THEN s.total_amount ELSE 0 END), 2) AS card_revenue,
    ROUND(SUM(CASE WHEN s.payment_mode = 'credit' THEN s.total_amount ELSE 0 END), 2) AS credit_revenue
FROM sales s
WHERE s.status = 'active'
GROUP BY substr(s.sold_at, 1, 10);

DROP VIEW IF EXISTS v_hourly_sales_heatmap;
CREATE VIEW v_hourly_sales_heatmap AS
SELECT
    CAST(strftime('%w', s.sold_at) AS INTEGER) AS day_of_week,
    CAST(substr(s.sold_at, 12, 2) AS INTEGER) AS hour_of_day,
    COUNT(*) AS transaction_count,
    SUM(s.quantity) AS total_units_sold,
    SUM(s.pour_ml * s.quantity) AS total_ml_sold,
    ROUND(SUM(s.total_amount), 2) AS total_revenue
FROM sales s
WHERE s.status = 'active'
GROUP BY
    CAST(strftime('%w', s.sold_at) AS INTEGER),
    CAST(substr(s.sold_at, 12, 2) AS INTEGER);

DROP VIEW IF EXISTS v_monthly_brand_sales;
CREATE VIEW v_monthly_brand_sales AS
SELECT
    substr(s.sold_at, 1, 7) AS sale_month,
    s.sku_id,
    sk.brand_name,
    sk.category,
    sk.size_ml,
    COUNT(*) AS transaction_count,
    SUM(s.quantity) AS total_units_sold,
    SUM(s.pour_ml * s.quantity) AS total_ml_sold,
    ROUND(SUM(s.total_amount), 2) AS total_revenue
FROM sales s
JOIN skus sk ON sk.id = s.sku_id
WHERE s.status = 'active'
GROUP BY
    substr(s.sold_at, 1, 7),
    s.sku_id,
    sk.brand_name,
    sk.category,
    sk.size_ml;
"""


def utc_now_iso() -> str:
    """Return a strictly monotonic, lexicographically sortable UTC ISO-8601 timestamp."""
    global _LAST_UTC_DT
    with _TS_LOCK:
        now = datetime.now(timezone.utc)
        if _LAST_UTC_DT is not None and now <= _LAST_UTC_DT:
            now = _LAST_UTC_DT + timedelta(microseconds=1)
        _LAST_UTC_DT = now
        return now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a configured SQLite connection with foreign keys, WAL, and busy timeout."""
    resolved_path = Path(db_path) if db_path is not None else get_db_path()
    resolved_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(resolved_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def atomic_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block inside an explicit SQLite transaction (or nested SAVEPOINT) guarded by DB_WRITE_LOCK."""
    with DB_WRITE_LOCK:
        if conn.in_transaction:
            savepoint_name = f"sp_{id(conn)}_{datetime.now(timezone.utc).microsecond}"
            conn.execute(f"SAVEPOINT {savepoint_name};")
            try:
                yield conn
            except Exception:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name};")
                conn.execute(f"RELEASE SAVEPOINT {savepoint_name};")
                raise
            else:
                conn.execute(f"RELEASE SAVEPOINT {savepoint_name};")
        else:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            else:
                conn.execute("COMMIT;")


_SALES_REVERSAL_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("status", "TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided', 'replaced'))"),
    ("void_reason", "TEXT"),
    ("restocked", "INTEGER NOT NULL DEFAULT 0"),
    ("reversed_by", "INTEGER REFERENCES users(id)"),
    ("reversed_at", "TEXT"),
    ("replaced_by_sale_id", "INTEGER REFERENCES sales(id)"),
)


def _migrate_sales_reversal_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add append-only reversal columns to existing pre-Phase-5.5 ``sales`` tables."""
    existing_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(sales);").fetchall()
    }
    for col_name, col_def in _SALES_REVERSAL_MIGRATIONS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE sales ADD COLUMN {col_name} {col_def};")


def init_db(db_path: Path | str | None = None) -> Path:
    """Initialize all BREW v2 tables, idempotent migrations, indexes, and read-only analytics views."""
    resolved_path = Path(db_path) if db_path is not None else get_db_path()
    with closing(get_connection(resolved_path)) as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_sales_reversal_columns(conn)
        conn.executescript(VIEWS_SQL)
    return resolved_path


def backup_db(
    db_path: Path | str | None = None,
    backup_dir: Path | str | None = None,
) -> Path:
    """Safely back up the SQLite database using ``sqlite3.Connection.backup()``."""
    src_path = Path(db_path) if db_path is not None else get_db_path()
    if not src_path.exists():
        raise FileNotFoundError(f"Database file not found: {src_path}")

    target_dir = Path(backup_dir) if backup_dir is not None else get_backups_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    backup_path = target_dir / f"brew_backup_{stamp}.db"

    with closing(get_connection(src_path)) as src_conn:
        with closing(sqlite3.connect(str(backup_path))) as dst_conn:
            src_conn.backup(dst_conn)

    return backup_path
