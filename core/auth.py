"""Authentication, bcrypt password handling, session model, and RBAC guards."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Any

import bcrypt

from core.db import atomic_transaction, utc_now_iso

VALID_ROLES = frozenset({"admin", "cashier"})

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "admin123"
DEFAULT_CASHIER_USERNAME = "cashier"
DEFAULT_CASHIER_PASSWORD = "cashier123"


class PermissionDeniedError(PermissionError):
    """Raised when an unauthenticated or unauthorized user attempts a protected action."""


@dataclass(frozen=True)
class AuthSession:
    """Represents the currently authenticated user session."""

    user_id: int
    username: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_authenticated(self) -> bool:
        return self.user_id is not None and self.role in VALID_ROLES


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using bcrypt."""
    if not isinstance(plain_password, str) or not plain_password:
        raise ValueError("Password must be a non-empty string.")
    hashed = bcrypt.hashpw(plain_password.encode("utf-8"), bcrypt.gensalt())
    return hashed.decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored bcrypt hash."""
    if not plain_password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            password_hash.encode("utf-8"),
        )
    except ValueError:
        return False


def require_authenticated(session: AuthSession | None) -> AuthSession:
    """Ensure a valid authenticated session is present."""
    if session is None or not isinstance(session, AuthSession) or not session.is_authenticated:
        raise PermissionDeniedError("Authentication required.")
    return session


def require_admin(session: AuthSession | None) -> AuthSession:
    """Ensure the session belongs to an authenticated admin user."""
    valid_session = require_authenticated(session)
    if not valid_session.is_admin:
        raise PermissionDeniedError(
            f"Admin privileges required (current role: {valid_session.role!r})."
        )
    return valid_session


def authenticate(
    conn: sqlite3.Connection,
    username: str,
    password: str,
) -> AuthSession | None:
    """Verify credentials against active users and return an ``AuthSession`` or ``None``."""
    if not username or not password:
        return None
    row = conn.execute(
        "SELECT id, username, password_hash, role, is_active FROM users WHERE username = ?;",
        (username.strip(),),
    ).fetchone()
    if row is None or not row["is_active"]:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return AuthSession(
        user_id=int(row["id"]),
        username=str(row["username"]),
        role=str(row["role"]),
    )


def ensure_default_users(conn: sqlite3.Connection) -> bool:
    """Create default admin and cashier accounts ONLY if the ``users`` table is empty.

    Returns ``True`` if default users were created, ``False`` if users already existed.
    """
    row = conn.execute("SELECT COUNT(*) AS cnt FROM users;").fetchone()
    if row is not None and int(row["cnt"]) > 0:
        return False

    now = utc_now_iso()
    admin_hash = hash_password(DEFAULT_ADMIN_PASSWORD)
    cashier_hash = hash_password(DEFAULT_CASHIER_PASSWORD)

    with atomic_transaction(conn):
        recheck = conn.execute("SELECT COUNT(*) AS cnt FROM users;").fetchone()
        if recheck is not None and int(recheck["cnt"]) > 0:
            return False
        conn.execute(
            """
            INSERT INTO users (username, password_hash, role, is_active, created_at)
            VALUES (?, ?, 'admin', 1, ?);
            """,
            (DEFAULT_ADMIN_USERNAME, admin_hash, now),
        )
        conn.execute(
            """
            INSERT INTO users (username, password_hash, role, is_active, created_at)
            VALUES (?, ?, 'cashier', 1, ?);
            """,
            (DEFAULT_CASHIER_USERNAME, cashier_hash, now),
        )
    return True


def create_user(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    username: str,
    password: str,
    role: str,
) -> int:
    """Create a new local user account (ADMIN ONLY) and return its ``user_id``."""
    require_admin(session)
    cleaned_user = (username or "").strip()
    if not cleaned_user:
        raise ValueError("Username must be non-empty.")
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role {role!r}; must be one of {sorted(VALID_ROLES)}.")

    pw_hash = hash_password(password)
    now = utc_now_iso()
    with atomic_transaction(conn):
        existing = conn.execute(
            "SELECT id FROM users WHERE LOWER(username) = LOWER(?);",
            (cleaned_user,),
        ).fetchone()
        if existing is not None:
            raise ValueError(f"Username {cleaned_user!r} already exists.")
        cursor = conn.execute(
            """
            INSERT INTO users (username, password_hash, role, is_active, created_at)
            VALUES (?, ?, ?, 1, ?);
            """,
            (cleaned_user, pw_hash, role, now),
        )
        return int(cursor.lastrowid)


def change_password(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    target_user_id: int,
    new_password: str,
    current_password: str | None = None,
) -> bool:
    """Change a user's password (admin can reset any user; cashier can only change own with current password)."""
    actor = require_authenticated(session)
    if not actor.is_admin and int(target_user_id) != int(actor.user_id):
        raise PermissionDeniedError("Cashiers can only change their own password.")

    row = conn.execute(
        "SELECT id, password_hash FROM users WHERE id = ?;",
        (int(target_user_id),),
    ).fetchone()
    if row is None:
        raise ValueError(f"User id={target_user_id} not found.")

    if not actor.is_admin:
        if not current_password or not verify_password(current_password, str(row["password_hash"])):
            raise PermissionDeniedError("Current password verification failed.")

    new_hash = hash_password(new_password)
    with atomic_transaction(conn):
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?;",
            (new_hash, int(target_user_id)),
        )
    return True


def set_user_active(
    conn: sqlite3.Connection,
    session: AuthSession | None,
    target_user_id: int,
    is_active: bool,
) -> dict[str, Any]:
    """Activate or deactivate a user account (ADMIN ONLY; prevents deactivating the last active admin)."""
    require_admin(session)
    active_int = 1 if bool(is_active) else 0

    with atomic_transaction(conn):
        row = conn.execute(
            "SELECT id, username, role, is_active, created_at FROM users WHERE id = ?;",
            (int(target_user_id),),
        ).fetchone()
        if row is None:
            raise ValueError(f"User id={target_user_id} not found.")

        if active_int == 0 and str(row["role"]) == "admin" and int(row["is_active"]) == 1:
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND is_active = 1;"
            ).fetchone()
            if int(cnt_row["cnt"]) <= 1:
                raise ValueError("Cannot deactivate the last active admin account.")

        conn.execute(
            "UPDATE users SET is_active = ? WHERE id = ?;",
            (active_int, int(target_user_id)),
        )
        updated = conn.execute(
            "SELECT id, username, role, is_active, created_at FROM users WHERE id = ?;",
            (int(target_user_id),),
        ).fetchone()
        return dict(updated)


def list_users(conn: sqlite3.Connection, session: AuthSession | None) -> list[dict[str, Any]]:
    """Return all user accounts without password hashes (ADMIN ONLY)."""
    require_admin(session)
    rows = conn.execute(
        "SELECT id, username, role, is_active, created_at FROM users ORDER BY id ASC;"
    ).fetchall()
    return [dict(r) for r in rows]
