from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlsplit

from config import (
    DATABASE, FREE_API_CALLS_PER_DAY, FREE_AI_CALLS_PER_DAY,
    FREE_MAX_FILE_SIZE_MB, FREE_CONCURRENT_JOBS, AI_SETTINGS_ENCRYPTION_KEY,
    PAYMENT_GATEWAY_FEE_PERCENT, PAYMENT_GATEWAY_FEE_GST_PERCENT, BLUESMINDS_API_KEY,
    BLUESMINDS_BASE_URL, BLUESMINDS_MODEL, GEMINI_API_KEY, GEMINI_MODEL,
    SESSION_SECRET_KEY,
    OPENAI_API_KEY, AI_PROVIDER,
    NVIDIA_API_KEY, NVIDIA_BASE_URL, NVIDIA_PRIMARY_MODEL, NVIDIA_FALLBACK_MODEL,
)


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 30000;")
    connection.execute("PRAGMA journal_mode = WAL;")
    connection.execute("PRAGMA synchronous = NORMAL;")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


@contextmanager
def _database_initialization_lock():
    """Serialize schema setup across Uvicorn worker processes.

    Each spawned worker imports ``server`` independently. Without this lock,
    their simultaneous ``PRAGMA journal_mode=WAL`` / migration calls can race
    during a cold start and leave one or more workers unable to boot.
    """
    lock_path = Path(DATABASE).with_suffix(Path(DATABASE).suffix + ".init.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()

        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 120
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the database initialization lock")
                    time.sleep(0.05)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def init_db() -> None:
    with _database_initialization_lock():
        with closing(connect()) as connection:
            # Enable incremental vacuum for new databases without forcing a blocking
            # full VACUUM against an existing production database.
            if connection.execute("PRAGMA page_count").fetchone()[0] == 0:
                connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    tier TEXT NOT NULL DEFAULT 'free',
                    payment_customer_id TEXT,
                    cashfree_order_id TEXT,
                    payment_method TEXT,
                    subscription_status TEXT DEFAULT 'inactive',
                    subscription_expires_at REAL,
                    last_seen_at REAL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_keys (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL,
                    last_used_at REAL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    guest_token TEXT,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    warning TEXT,
                    output_name TEXT,
                    output_size INTEGER,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    first_downloaded_at REAL
                );
                CREATE TABLE IF NOT EXISTS rate_limits (
                    subject TEXT PRIMARY KEY,
                    window_started REAL NOT NULL,
                    request_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_usage (
                    subject TEXT NOT NULL,
                    usage_date TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (subject, usage_date)
                );
                CREATE TABLE IF NOT EXISTS billing_events (
                    id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    customer_id TEXT,
                    payload TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_users_cashfree_order_id
                    ON users(cashfree_order_id);
                CREATE INDEX IF NOT EXISTS idx_billing_events_created_at
                    ON billing_events(created_at);
                CREATE TABLE IF NOT EXISTS password_resets (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    key TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    job_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_job_submission_keys (
                    key_hash TEXT PRIMARY KEY,
                    subject TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    guest_token TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_app_job_submission_expiry
                    ON app_job_submission_keys(expires_at);
                CREATE TABLE IF NOT EXISTS app_waitlist (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    platform TEXT NOT NULL DEFAULT 'all',
                    created_at REAL NOT NULL,
                    ip_address TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_waitlist_email ON app_waitlist(email);
                CREATE TABLE IF NOT EXISTS email_otps (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    otp_hash TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    payload_json TEXT DEFAULT '{}',
                    attempts INTEGER DEFAULT 0,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_email_otps_lookup ON email_otps(email, purpose);
                CREATE TABLE IF NOT EXISTS email_otp_attempt_limits (
                    email TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    window_started REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (email, purpose)
                );
                CREATE TABLE IF NOT EXISTS email_otp_resend_state (
                    email TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    window_started REAL NOT NULL,
                    send_count INTEGER NOT NULL DEFAULT 0,
                    last_sent_at REAL NOT NULL,
                    PRIMARY KEY (email, purpose)
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    user_id TEXT,
                    email TEXT,
                    ip_address TEXT,
                    user_agent TEXT,
                    details TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at);
                CREATE INDEX IF NOT EXISTS idx_audit_logs_email ON audit_logs(email);
                CREATE TABLE IF NOT EXISTS admin_auth_state (
                    id TEXT PRIMARY KEY DEFAULT 'current',
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0,
                    last_attempt_at REAL,
                    pending_otp_hash TEXT,
                    otp_expires_at REAL,
                    session_token_hash TEXT,
                    session_expires_at REAL
                );
                INSERT OR IGNORE INTO admin_auth_state (id, failed_attempts, locked_until) VALUES ('current', 0, 0);
                CREATE TABLE IF NOT EXISTS admin_challenges (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    otp_hash TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(email, client_ip)
                );
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL UNIQUE,
                    email TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    device_name TEXT NOT NULL DEFAULT 'Unknown device',
                    created_at REAL NOT NULL,
                    last_active_at REAL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS admin_code_challenges (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS admin_recovery_challenges (
                    id TEXT PRIMARY KEY,
                    client_ip TEXT NOT NULL UNIQUE,
                    otp_hash TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS admin_auth_attempts (
                    client_ip TEXT PRIMARY KEY,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0,
                    last_attempt_at REAL NOT NULL,
                    verification_required INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS user_feedbacks (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    email TEXT,
                    rating INTEGER NOT NULL DEFAULT 5,
                    category TEXT NOT NULL DEFAULT 'general',
                    message TEXT NOT NULL,
                    ip_address TEXT,
                    created_at REAL NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_feedbacks_created_at ON user_feedbacks(created_at);
                CREATE TABLE IF NOT EXISTS support_tickets (
                    id TEXT PRIMARY KEY,
                    ticket_ref TEXT NOT NULL,
                    user_id TEXT,
                    email TEXT NOT NULL,
                    category TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    message TEXT NOT NULL,
                    order_id TEXT DEFAULT '',
                    page_context TEXT DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'open',
                    ip_address TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_reply TEXT,
                    replied_at REAL,
                    replied_by TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_support_tickets_created_at ON support_tickets(created_at);
                CREATE INDEX IF NOT EXISTS idx_support_tickets_user_id ON support_tickets(user_id);
                CREATE TABLE IF NOT EXISTS admin_system_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkout_return_nonces (
                    nonce TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL
                );
                """
            )
            # Migrate existing users and jobs tables if columns don't exist yet
            for col_name, col_sql in [
                ("tier", "TEXT NOT NULL DEFAULT 'free'"),
                ("payment_customer_id", "TEXT"),
                ("cashfree_order_id", "TEXT"),
                ("payment_method", "TEXT"),
                ("subscription_status", "TEXT DEFAULT 'inactive'"),
                ("subscription_expires_at", "REAL"),
                ("last_seen_at", "REAL"),
            ]:
                try:
                    connection.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_sql}")
                except sqlite3.OperationalError:
                    pass
            try:
                connection.execute("ALTER TABLE jobs ADD COLUMN guest_token TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                connection.execute("ALTER TABLE jobs ADD COLUMN warning TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                connection.execute("ALTER TABLE jobs ADD COLUMN first_downloaded_at REAL")
            except sqlite3.OperationalError:
                pass
            for admin_col, admin_col_sql in [
                ("user_agent", "TEXT NOT NULL DEFAULT ''"),
                ("device_name", "TEXT NOT NULL DEFAULT 'Unknown device'"),
                ("last_active_at", "REAL"),
            ]:
                try:
                    connection.execute(f"ALTER TABLE admin_sessions ADD COLUMN {admin_col} {admin_col_sql}")
                except sqlite3.OperationalError:
                    pass
            try:
                connection.execute("ALTER TABLE admin_auth_attempts ADD COLUMN verification_required INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            for sup_col, sup_sql in [
                ("last_reply", "TEXT"),
                ("replied_at", "REAL"),
                ("replied_by", "TEXT"),
            ]:
                try:
                    connection.execute(f"ALTER TABLE support_tickets ADD COLUMN {sup_col} {sup_sql}")
                except sqlite3.OperationalError:
                    pass
            for table_name in ("admin_challenges", "admin_recovery_challenges"):
                try:
                    connection.execute(f"ALTER TABLE {table_name} ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                except sqlite3.OperationalError:
                    pass

            # One-way migration for databases created by the pre-Cashfree schema.
            # The legacy identifier is constructed rather than referenced in the
            # application contract, so all new reads and writes stay provider-neutral.
            legacy_payment_column = "_".join(("stripe", "customer", "id"))
            columns = {row[1] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
            if legacy_payment_column in columns:
                connection.execute(
                    f"UPDATE users SET payment_customer_id = COALESCE(payment_customer_id, [{legacy_payment_column}]) "
                    f"WHERE [{legacy_payment_column}] IS NOT NULL"
                )

            connection.commit()


def _password_hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 210_000).hex()


def create_user(email: str, password: str) -> str:
    cleaned_email = email.lower().strip()
    if "@" not in cleaned_email or "." not in cleaned_email:
        raise ValueError("Please provide a valid email address.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    user_id = uuid.uuid4().hex
    salt = secrets.token_hex(16)
    with closing(connect()) as connection:
        connection.execute(
            """
            INSERT INTO users (id, email, password_hash, salt, created_at, tier, subscription_status)
            VALUES (?, ?, ?, ?, ?, 'free', 'inactive')
            """,
            (user_id, cleaned_email, _password_hash(password, salt), salt, time.time())
        )
        connection.commit()
    return user_id


def create_user_with_hash(email: str, password_hash: str, salt: str) -> str:
    cleaned_email = email.lower().strip()
    if "@" not in cleaned_email or "." not in cleaned_email:
        raise ValueError("Please provide a valid email address.")
    user_id = uuid.uuid4().hex
    with closing(connect()) as connection:
        connection.execute(
            """
            INSERT INTO users (id, email, password_hash, salt, created_at, tier, subscription_status)
            VALUES (?, ?, ?, ?, ?, 'free', 'inactive')
            """,
            (user_id, cleaned_email, password_hash, salt, time.time())
        )
        connection.commit()
    return user_id


def record_audit_event(
    event_type: str,
    email: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    details: str | None = None,
    user_id: str | None = None
) -> str:
    log_id = uuid.uuid4().hex
    with closing(connect()) as connection:
        connection.execute(
            """
            INSERT INTO audit_logs (id, event_type, user_id, email, ip_address, user_agent, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (log_id, event_type, user_id, (email or "").lower().strip(), ip_address or "", user_agent or "", details or "", time.time())
        )
        connection.commit()
    return log_id


def _audit_date_bounds(date_str: str | None) -> tuple[float, float] | None:
    clean = str(date_str or "").strip()
    if not clean or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean):
        return None
    try:
        day = __import__("datetime").datetime.strptime(clean, "%Y-%m-%d").replace(
            tzinfo=__import__("datetime").timezone.utc
        )
        start_ts = day.timestamp()
        return start_ts, start_ts + 86400.0
    except ValueError:
        return None


def get_recent_audit_logs(limit: int = 50, offset: int = 0, date_str: str | None = None) -> list[dict]:
    safe_limit = max(1, min(500, int(limit or 50)))
    safe_offset = max(0, int(offset or 0))
    bounds = _audit_date_bounds(date_str)
    with closing(connect()) as connection:
        if bounds:
            rows = connection.execute(
                "SELECT * FROM audit_logs WHERE created_at >= ? AND created_at < ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (bounds[0], bounds[1], safe_limit, safe_offset),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (safe_limit, safe_offset),
            ).fetchall()
        return [dict(r) for r in rows]


def get_audit_logs_count(date_str: str | None = None) -> int:
    bounds = _audit_date_bounds(date_str)
    with closing(connect()) as connection:
        if bounds:
            row = connection.execute(
                "SELECT COUNT(*) as cnt FROM audit_logs WHERE created_at >= ? AND created_at < ?",
                bounds,
            ).fetchone()
        else:
            row = connection.execute("SELECT COUNT(*) as cnt FROM audit_logs").fetchone()
        return int(row["cnt"]) if row else 0


def invalidate_admin_sessions_on_secret_change(secret_fingerprint: str) -> bool:
    """Revoke prior admin sessions/challenges when env credentials rotate (ID 101)."""
    clean_fp = str(secret_fingerprint or "").strip()
    if not clean_fp:
        return False
    now = time.time()
    rotated = False
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT value FROM admin_system_settings WHERE key = 'admin_secret_fingerprint'"
        ).fetchone()
        previous = str(row["value"] or "").strip() if row else ""
        has_legacy_sessions = False
        if not previous:
            has_legacy_sessions = bool(
                connection.execute("SELECT 1 FROM admin_sessions LIMIT 1").fetchone()
            )
        if (previous and not secrets.compare_digest(previous, clean_fp)) or has_legacy_sessions:
            connection.execute("DELETE FROM admin_sessions")
            connection.execute("DELETE FROM admin_challenges")
            connection.execute("DELETE FROM admin_code_challenges")
            connection.execute(
                """
                INSERT INTO audit_logs (id, event_type, user_id, email, ip_address, user_agent, details, created_at)
                VALUES (?, 'admin_credentials_rotated', NULL, '', '', '', ?, ?)
                """,
                (uuid.uuid4().hex, "Revoked existing admin sessions after env credential update.", now),
            )
            rotated = True
        connection.execute(
            """
            INSERT INTO admin_system_settings (key, value, updated_at)
            VALUES ('admin_secret_fingerprint', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (clean_fp, now),
        )
        connection.commit()
    return rotated


def verify_user_credentials(email: str, password: str) -> dict | None:
    cleaned_email = email.lower().strip()
    with closing(connect()) as connection:
        user = connection.execute("SELECT * FROM users WHERE email = ?", (cleaned_email,)).fetchone()
        if not user or not secrets.compare_digest(_password_hash(password, user["salt"]), user["password_hash"]):
            return None
        return dict(user)


def create_session_for_user(user_id: str) -> dict:
    with closing(connect()) as connection:
        user = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise ValueError("User not found.")
        token = secrets.token_urlsafe(48)
        expires_at = time.time() + (14 * 24 * 3600)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        connection.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash, user["id"], expires_at))
        connection.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (time.time(), user["id"]))
        connection.commit()
        return {
            "token": token,
            "user_id": user["id"],
            "email": user["email"],
            "tier": user["tier"] if "tier" in user.keys() else "free",
            "expires_at": expires_at
        }


def create_session(email: str, password: str) -> dict:
    cleaned_email = email.lower().strip()
    with closing(connect()) as connection:
        user = connection.execute("SELECT * FROM users WHERE email = ?", (cleaned_email,)).fetchone()
        if not user or not secrets.compare_digest(_password_hash(password, user["salt"]), user["password_hash"]):
            raise ValueError("Invalid email or password.")
        token = secrets.token_urlsafe(48)
        expires_at = time.time() + (14 * 24 * 3600)  # 14 days session
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        connection.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash, user["id"], expires_at))
        connection.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (time.time(), user["id"]))
        connection.commit()
        return {
            "token": token,
            "user_id": user["id"],
            "email": user["email"],
            "tier": user["tier"] if "tier" in user.keys() else "free",
            "expires_at": expires_at
        }


def delete_session(token: str) -> bool:
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with closing(connect()) as connection:
        res = connection.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        connection.commit()
        return res.rowcount > 0


def create_google_session(email: str) -> dict:
    cleaned_email = email.lower().strip()
    user = get_user_by_email(cleaned_email)
    if not user:
        user_id = create_user(cleaned_email, f"GooglePass_{secrets.token_hex(16)}!")
    else:
        user_id = user["id"]

    token = secrets.token_urlsafe(48)
    expires_at = time.time() + (14 * 24 * 3600)  # 14 days session
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with closing(connect()) as connection:
        connection.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash, user_id, expires_at))
        connection.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (time.time(), user_id))
        connection.commit()
    user_data = get_user(user_id)
    return {
        "token": token,
        "user_id": user_id,
        "email": cleaned_email,
        "tier": user_data.get("tier", "free") if user_data else "free",
        "expires_at": expires_at
    }



def get_user(user_id: str) -> dict | None:
    with closing(connect()) as connection:
        row = connection.execute(
            """
            SELECT * FROM users WHERE id = ?
            """,
            (user_id,)
        ).fetchone()
        return dict(row) if row else None


def get_user_by_email(email: str) -> dict | None:
    cleaned_email = email.lower().strip()
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE email = ?",
            (cleaned_email,)
        ).fetchone()
        return dict(row) if row else None


def get_user_by_payment_order(order_id: str) -> dict | None:
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE cashfree_order_id = ?",
            (order_id,)
        ).fetchone()
        return dict(row) if row else None


def create_password_reset_token(email: str) -> tuple[str, str] | None:
    """
    Generates a secure, 30-minute password reset token for a user.
    Returns (raw_token, user_id) or None if user does not exist.
    """
    cleaned_email = email.lower().strip()
    user = get_user_by_email(cleaned_email)
    if not user:
        return None

    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    expires_at = time.time() + (30 * 60)  # 30 minutes validity
    now = time.time()

    with closing(connect()) as connection:
        # Invalidate any prior unused reset tokens for this user
        connection.execute(
            "UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0",
            (user["id"],)
        )
        connection.execute(
            "INSERT INTO password_resets (token_hash, user_id, expires_at, used, created_at) VALUES (?, ?, ?, 0, ?)",
            (token_hash, user["id"], expires_at, now)
        )
        connection.commit()

    return raw_token, user["id"]


def verify_and_consume_reset_token(token: str, new_password: str) -> bool:
    """
    Validates the reset token and updates the user's password.
    Invalidates all existing sessions for security.
    """
    if len(new_password) < 8:
        raise ValueError("Password must be at least 8 characters.")

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()

    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT user_id, expires_at, used FROM password_resets WHERE token_hash = ?",
            (token_hash,)
        ).fetchone()

        if not row:
            return False
        if row["used"] == 1 or row["expires_at"] < now:
            return False

        user_id = row["user_id"]
        salt = secrets.token_hex(16)
        pw_hash = _password_hash(new_password, salt)

        # Update password
        connection.execute(
            "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
            (pw_hash, salt, user_id)
        )
        # Mark token as used
        connection.execute(
            "UPDATE password_resets SET used = 1 WHERE token_hash = ?",
            (token_hash,)
        )
        # Invalidate all active user sessions upon password reset
        connection.execute(
            "DELETE FROM sessions WHERE user_id = ?",
            (user_id,)
        )
        connection.commit()
        return user_id


def update_user_password(user_id: str, old_password: str, new_password: str) -> bool:
    """
    Verifies old password and updates user's password.
    """
    if len(new_password) < 8:
        raise ValueError("New password must be at least 8 characters.")

    with closing(connect()) as connection:
        user = connection.execute("SELECT password_hash, salt FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise ValueError("User not found.")

        if not secrets.compare_digest(_password_hash(old_password, user["salt"]), user["password_hash"]):
            raise ValueError("Incorrect current password.")

        salt = secrets.token_hex(16)
        pw_hash = _password_hash(new_password, salt)

        connection.execute(
            "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
            (pw_hash, salt, user_id)
        )
        connection.commit()
        return user_id


def add_waitlist_entry(email: str, platform: str = "all", ip_address: str = "") -> dict:
    if not isinstance(email, str):
        raise ValueError("Please provide a valid email address.")
    cleaned_email = email.lower().strip()
    if len(cleaned_email) > 254 or not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", cleaned_email):
        raise ValueError("Please provide a valid email address.")
    valid_platforms = {"all", "windows", "macos", "linux", "android", "ios"}
    if not isinstance(platform, str) or len(platform.strip()) > 32 or any(ord(char) < 32 for char in platform):
        raise ValueError("Please provide a supported platform name.")
    clean_platform = platform.lower().strip()
    if clean_platform not in valid_platforms:
        raise ValueError("Please provide a supported platform name.")
    entry_id = uuid.uuid4().hex
    now = time.time()
    with closing(connect()) as connection:
        existing = connection.execute("SELECT id, created_at FROM app_waitlist WHERE email = ?", (cleaned_email,)).fetchone()
        if not existing:
            connection.execute(
                "INSERT INTO app_waitlist (id, email, platform, created_at, ip_address) VALUES (?, ?, ?, ?, ?)",
                (entry_id, cleaned_email, clean_platform, now, ip_address)
            )
            connection.commit()
            created_time = now
        else:
            created_time = existing[1]
        pos = connection.execute("SELECT COUNT(*) FROM app_waitlist WHERE created_at <= ?", (created_time,)).fetchone()[0]
    return {"status": "success", "email": cleaned_email, "platform": clean_platform, "waitlist_position": pos}


def get_waitlist_count() -> int:
    with closing(connect()) as connection:
        row = connection.execute("SELECT COUNT(*) FROM app_waitlist").fetchone()
        return row[0] if row else 0


def create_email_otp(
    email: str,
    purpose: str,
    payload_dict: dict | None = None,
    expires_in: int = 600,
    replace_existing: bool = True,
) -> str:
    """
    Generates a secure 6-digit random code, hashes it with SHA-256,
    stores it in the email_otps table, and returns the plaintext OTP string.
    """
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    otp = f"{secrets.randbelow(1_000_000):06d}"
    otp_hash = hashlib.sha256(otp.encode()).hexdigest()
    now = time.time()
    record_id = uuid.uuid4().hex
    payload_str = json.dumps(payload_dict) if payload_dict is not None else "{}"

    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        prev = connection.execute(
            "SELECT payload_json, created_at FROM email_otps WHERE email = ? AND purpose = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cleaned_email, clean_purpose)
        ).fetchone()
        if payload_dict is None and prev and prev["payload_json"]:
            payload_str = prev["payload_json"]
        if replace_existing:
            connection.execute(
                "DELETE FROM email_otps WHERE email = ? AND purpose = ?",
                (cleaned_email, clean_purpose)
            )
        elif prev and prev["created_at"] is not None:
            now = max(now, float(prev["created_at"]) + 0.001)
        expires_at = now + expires_in
        connection.execute(
            "INSERT INTO email_otps (id, email, otp_hash, purpose, payload_json, attempts, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (record_id, cleaned_email, otp_hash, clean_purpose, payload_str, expires_at, now)
        )
        resend_state = connection.execute(
            "SELECT window_started, send_count FROM email_otp_resend_state WHERE email = ? AND purpose = ?",
            (cleaned_email, clean_purpose)
        ).fetchone()
        if not resend_state or now - resend_state["window_started"] >= 86400:
            connection.execute(
                "INSERT OR REPLACE INTO email_otp_resend_state (email, purpose, window_started, send_count, last_sent_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (cleaned_email, clean_purpose, now, now)
            )
        else:
            connection.execute(
                "UPDATE email_otp_resend_state SET send_count = send_count + 1, last_sent_at = ? "
                "WHERE email = ? AND purpose = ?",
                (now, cleaned_email, clean_purpose)
            )
        connection.commit()

    return otp


def delete_email_otp(email: str, purpose: str, otp_code: str | None = None) -> None:
    """Remove an undelivered OTP; resend flows never retain an older code."""
    with closing(connect()) as connection:
        if otp_code is None:
            connection.execute(
                "DELETE FROM email_otps WHERE email = ? AND purpose = ?",
                (email.lower().strip(), purpose.lower().strip())
            )
        else:
            otp_hash = hashlib.sha256(str(otp_code).strip().encode()).hexdigest()
            connection.execute(
                "DELETE FROM email_otps WHERE email = ? AND purpose = ? AND otp_hash = ?",
                (email.lower().strip(), purpose.lower().strip(), otp_hash)
            )
        connection.commit()


def retire_older_email_otps(email: str, purpose: str, keep_code: str) -> None:
    """Retire any earlier OTP challenges after a newly sent resend code succeeds."""
    keep_hash = hashlib.sha256(str(keep_code).strip().encode()).hexdigest()
    with closing(connect()) as connection:
        connection.execute(
            "DELETE FROM email_otps WHERE email = ? AND purpose = ? AND otp_hash != ?",
            (email.lower().strip(), purpose.lower().strip(), keep_hash),
        )
        connection.commit()


def verify_email_otp(email: str, purpose: str, code: str) -> dict | None:
    """
    Validates a 6-digit OTP code against the database.
    Enforces maximum 5 code checks and expiry time.
    On success: consumes (deletes) the OTP record and returns the payload dict.
    On failure: increments attempts count and returns None.
    """
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    clean_code = re.sub(r"[\s\-\u200b-\u200d\ufeff]", "", str(code or ""))
    now = time.time()

    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT id, otp_hash, payload_json, attempts, expires_at "
            "FROM email_otps WHERE email = ? AND purpose = ? "
            "ORDER BY created_at DESC, rowid DESC",
            (cleaned_email, clean_purpose)
        ).fetchall()

        if not rows:
            return None

        latest = rows[0]
        # Older unexpired records can exist after an upgrade from the previous
        # overlap behavior. Only the newest challenge may ever be accepted.
        connection.executemany(
            "DELETE FROM email_otps WHERE id = ?",
            [(row["id"],) for row in rows[1:]],
        )
        if latest["expires_at"] < now or latest["attempts"] >= 5:
            connection.execute("DELETE FROM email_otps WHERE id = ?", (latest["id"],))
            connection.commit()
            return None

        candidate_hash = hashlib.sha256(clean_code.encode()).hexdigest()
        if secrets.compare_digest(candidate_hash, latest["otp_hash"]):
            connection.execute("DELETE FROM email_otps WHERE id = ?", (latest["id"],))
            connection.commit()
            try:
                return json.loads(latest["payload_json"] or "{}")
            except Exception:
                return {}
        connection.executemany(
            "UPDATE email_otps SET attempts = attempts + 1 WHERE id = ?",
            [(latest["id"],)],
        )
        connection.commit()
        return None


def has_pending_email_otp(email: str, purpose: str) -> bool:
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    now = time.time()
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT expires_at FROM email_otps WHERE email = ? AND purpose = ? ORDER BY created_at DESC LIMIT 1",
            (cleaned_email, clean_purpose),
        ).fetchone()
    return bool(row and row["expires_at"] >= now)


def otp_account_lock_remaining(email: str, purpose: str) -> int:
    """Return the active per-account OTP lock time in seconds, or zero."""
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    now = time.time()
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT locked_until FROM email_otp_attempt_limits WHERE email = ? AND purpose = ?",
            (cleaned_email, clean_purpose)
        ).fetchone()
    return max(0, int(row["locked_until"] - now + 0.999)) if row and row["locked_until"] > now else 0


def record_otp_failure(email: str, purpose: str, max_attempts: int = 6, window_seconds: int = 600, lock_seconds: int = 900) -> int:
    """Record a failed OTP attempt and return active lock seconds when the limit is reached."""
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT window_started, attempts, locked_until FROM email_otp_attempt_limits WHERE email = ? AND purpose = ?",
            (cleaned_email, clean_purpose)
        ).fetchone()
        if row and row["locked_until"] > now:
            connection.rollback()
            return max(1, int(row["locked_until"] - now + 0.999))
        if not row or now - row["window_started"] >= window_seconds:
            window_started = now
            attempts = 1
        else:
            window_started = row["window_started"]
            attempts = int(row["attempts"]) + 1
        locked_until = now + lock_seconds if attempts >= max_attempts else 0
        connection.execute(
            "INSERT OR REPLACE INTO email_otp_attempt_limits (email, purpose, window_started, attempts, locked_until) "
            "VALUES (?, ?, ?, ?, ?)",
            (cleaned_email, clean_purpose, window_started, attempts, locked_until)
        )
        connection.commit()
    return max(1, int(locked_until - now + 0.999)) if locked_until else 0


def clear_otp_failures(email: str, purpose: str) -> None:
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    with closing(connect()) as connection:
        connection.execute(
            "DELETE FROM email_otp_attempt_limits WHERE email = ? AND purpose = ?",
            (cleaned_email, clean_purpose)
        )
        connection.commit()


def can_resend_otp(email: str, purpose: str, cooldown: int = 60) -> tuple[bool, int]:
    """
    Checks if a new OTP can be dispatched to this email.
    Returns (True, 0) if allowed, or (False, remaining_seconds) if cooldown is active.
    """
    cleaned_email = email.lower().strip()
    clean_purpose = purpose.lower().strip()
    now = time.time()

    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT window_started, send_count, last_sent_at FROM email_otp_resend_state "
            "WHERE email = ? AND purpose = ?",
            (cleaned_email, clean_purpose)
        ).fetchone()
        if not row:
            latest = connection.execute(
                "SELECT created_at FROM email_otps WHERE email = ? AND purpose = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (cleaned_email, clean_purpose)
            ).fetchone()
            if not latest:
                return True, 0
            elapsed = now - latest["created_at"]
            return (False, max(1, int(cooldown - elapsed + 0.999))) if elapsed < cooldown else (True, 0)

        if now - row["window_started"] >= 86400:
            return True, 0
        effective_cooldown = min(900, max(cooldown, cooldown * (2 ** max(0, int(row["send_count"]) - 1))))
        elapsed = now - row["last_sent_at"]
        if elapsed < effective_cooldown:
            return False, max(1, int(effective_cooldown - elapsed + 0.999))
        return True, 0


PAID_TIERS = ("pro", "developer", "student_pro", "cyber_cafe", "exam_pass")


def get_user_tier(user_id: str | None) -> str:
    if not user_id:
        return "free"
    with closing(connect()) as connection:
        row = connection.execute("SELECT tier, subscription_status, subscription_expires_at FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return "free"
        tier = (row["tier"] or "free").lower()
        status = (row["subscription_status"] or "").lower()
        expiration = row["subscription_expires_at"]
        if tier in PAID_TIERS and status in ("active", "trialing", "") and (expiration is None or expiration > time.time()):
            return tier
        return "free"


def set_user_tier(
    user_id: str,
    tier: str,
    status: str = "active",
    customer_id: str | None = None,
    subscription_id: str | None = None,
    expires_at: float | None = None,
    cashfree_order_id: str | None = None,
    payment_method: str | None = None,
) -> None:
    with closing(connect()) as connection:
        connection.execute(
            """
            UPDATE users SET 
                tier = ?,
                subscription_status = ?,
                payment_customer_id = COALESCE(?, payment_customer_id),
                cashfree_order_id = COALESCE(?, cashfree_order_id),
                payment_method = COALESCE(?, payment_method),
                subscription_expires_at = COALESCE(?, subscription_expires_at)
            WHERE id = ?
            """,
            (tier, status, customer_id, cashfree_order_id, payment_method, expires_at, user_id)
        )
        connection.commit()


_PLAN_TIER_RANK = {
    "free": 0,
    "exam_pass": 1,       # Rs 19 (24 hours)
    "student_pro": 2,     # Rs 49 (30 days)
    "pro": 3,             # Rs 250 Legacy Pro
    "developer": 4,       # Rs 299 Legacy Developer
    "cyber_cafe": 4,      # Rs 299 (30 days) All-In-One Pro & Developer
    "student_annual": 5,  # Rs 399 (365 days)
}


def has_active_higher_tier_for_plan(
    user: dict | sqlite3.Row | None,
    target_tier: str,
    now: float | None = None,
) -> tuple[bool, str]:
    """Return whether user holds an active higher-value plan that target_tier must not downgrade (IDs 549, 577)."""
    if not user:
        return False, ""
    ts = time.time() if now is None else now
    keys = set(user.keys()) if hasattr(user, "keys") else set()
    tier = str((user["tier"] if "tier" in keys else None) or "free").lower()
    target = str(target_tier or "free").lower()
    status = str((user["subscription_status"] if "subscription_status" in keys else None) or "").lower()
    exp = user["subscription_expires_at"] if "subscription_expires_at" in keys else None
    if _PLAN_TIER_RANK.get(tier, 0) > _PLAN_TIER_RANK.get(target, 0) and status in {"active", "trialing", ""}:
        if exp is None or float(exp) > ts:
            return True, tier
    return False, ""


def has_active_higher_tier_for_exam_pass(user: dict | sqlite3.Row | None, now: float | None = None) -> tuple[bool, str]:
    """Return whether user holds an active 30-day or legacy plan that an Exam Pass must not overwrite (ID 549)."""
    return has_active_higher_tier_for_plan(user, "exam_pass", now=now)


def verify_user_password(user_id: str, password: str) -> bool:
    """Verify a signed-in user's current password before destructive actions (ID 571)."""
    if not user_id or not password:
        return False
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT password_hash, salt FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not row or not row["password_hash"] or not row["salt"]:
            return False
        return secrets.compare_digest(_password_hash(password, row["salt"]), row["password_hash"])


def consume_checkout_return_nonce(nonce: str, expires_at: float) -> bool:
    """Atomically record a checkout-return nonce in SQLite across workers (ID 559)."""
    clean_nonce = str(nonce or "").strip()
    if not clean_nonce:
        return False
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM checkout_return_nonces WHERE expires_at < ?", (now,))
        cursor = connection.execute(
            "INSERT OR IGNORE INTO checkout_return_nonces (nonce, expires_at) VALUES (?, ?)",
            (clean_nonce, float(expires_at)),
        )
        connection.commit()
        return cursor.rowcount == 1


def settle_billing_order(user_id: str, order_id: str, tier: str, method: str, payment: dict) -> bool:
    now = time.time()
    expiration = now + 86400 if tier == "exam_pass" else now + 30 * 86400 if tier in {"student_pro", "cyber_cafe"} else None
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        user = connection.execute(
            "SELECT tier, subscription_status, subscription_expires_at FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if not user:
            return False
        has_higher, existing_tier = has_active_higher_tier_for_plan(user, tier, now)
        if has_higher:
            event_name = (
                "cashfree.exam_pass_blocked_active_plan"
                if tier == "exam_pass"
                else "cashfree.downgrade_blocked_active_plan"
            )
            event_suffix = "exam_blocked" if tier == "exam_pass" else "downgrade_blocked"
            connection.execute(
                f"""INSERT OR IGNORE INTO billing_events (id, event_type, customer_id, payload, created_at)
                   VALUES (?, '{event_name}', ?, ?, ?)""",
                (
                    f"{order_id}:{event_suffix}",
                    user_id,
                    json.dumps({"order_id": order_id, "existing_tier": existing_tier, "attempted_tier": tier, "payment": payment}),
                    now,
                ),
            )
            connection.commit()
            return False
        marker = connection.execute(
            """INSERT OR IGNORE INTO billing_events (id, event_type, customer_id, payload, created_at)
               VALUES (?, 'cashfree.order_verified', ?, ?, ?)""",
            (f"{order_id}:verified", user_id, json.dumps(payment), now),
        )
        if marker.rowcount:
            if (tier in {"student_pro", "cyber_cafe"} and user["tier"] == tier
                    and user["subscription_status"] in ("active", "trialing")
                    and user["subscription_expires_at"] and user["subscription_expires_at"] > now):
                expiration = user["subscription_expires_at"] + 30 * 86400
            connection.execute(
                """UPDATE users SET tier = ?, subscription_status = 'active',
                   subscription_expires_at = ?, payment_customer_id = ?, cashfree_order_id = ?, payment_method = ?
                   WHERE id = ?""",
                (tier, expiration, user_id, order_id, method, user_id),
            )
        connection.commit()
    return True


def revoke_order_entitlement(user_id: str, order_id: str, reason: str, event_payload: dict) -> bool:
    """Revoke paid plan entitlement when Cashfree reports a completed refund or chargeback (ID 550)."""
    if not order_id:
        return False
    now = time.time()
    clean_reason = str(reason or "refund").strip().lower()[:64]
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        target_user_id = user_id
        if not target_user_id:
            owner_row = connection.execute(
                "SELECT id FROM users WHERE cashfree_order_id = ?",
                (order_id,),
            ).fetchone()
            target_user_id = str(owner_row["id"]) if owner_row else ""
        if not target_user_id:
            connection.rollback()
            return False
        marker = connection.execute(
            """INSERT OR IGNORE INTO billing_events (id, event_type, customer_id, payload, created_at)
               VALUES (?, 'cashfree.order_refunded', ?, ?, ?)""",
            (
                f"{order_id}:refunded",
                target_user_id,
                json.dumps({"order_id": order_id, "user_id": target_user_id, "reason": clean_reason, "event": event_payload}),
                now,
            ),
        )
        revoked = False
        if marker.rowcount:
            user_row = connection.execute(
                "SELECT tier, cashfree_order_id FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if user_row and (
                user_row["cashfree_order_id"] == order_id
                or str(user_row["tier"] or "").lower() in PAID_TIERS
            ):
                connection.execute(
                    """UPDATE users
                       SET tier = 'free', subscription_status = 'refunded', subscription_expires_at = NULL
                       WHERE id = ? AND (cashfree_order_id = ? OR cashfree_order_id IS NULL)""",
                    (target_user_id, order_id),
                )
                revoked = True
        connection.commit()
    return revoked


def get_email_resend_cooldown(email: str, purpose: str, cooldown: int = 60) -> int:
    """Return the remaining seconds before another OTP resend can be requested."""
    allowed, remaining = can_resend_otp(email, purpose, cooldown=cooldown)
    return 0 if allowed else max(1, int(remaining))


def attach_billing_order(user_id: str, order_id: str) -> None:
    with closing(connect()) as connection:
        connection.execute("UPDATE users SET cashfree_order_id = ? WHERE id = ?", (order_id, user_id))
        connection.commit()


def get_user_billing_history(user_id: str, limit: int = 25) -> list[dict]:
    """Build deduplicated per-order payment history for Account/Billing display (ID 456)."""
    if not user_id:
        return []
    tier_labels = {
        "free": "Free",
        "exam_pass": "Exam Pass",
        "student_pro": "Student & Educator",
        "pro": "Legacy Pro",
        "developer": "Developer",
        "cyber_cafe": "All-In-One Pro & Developer",
    }
    with closing(connect()) as connection:
        user = connection.execute(
            "SELECT tier, subscription_status, subscription_expires_at, cashfree_order_id, payment_method FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        rows = connection.execute(
            """SELECT id, event_type, customer_id, payload, created_at
               FROM billing_events
               WHERE customer_id = ? OR payload LIKE ?
               ORDER BY created_at DESC LIMIT 200""",
            (user_id, f'%"{user_id}"%'),
        ).fetchall()

    orders: dict[str, dict] = {}
    for row in rows:
        event_id = str(row["id"] or "")
        event_type = str(row["event_type"] or "").lower()
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        order_obj = payload.get("order") or (payload.get("data") or {}).get("order") or {}
        order_id = (
            payload.get("order_id")
            or order_obj.get("order_id")
            or (event_id[:-9] if event_id.endswith(":verified") else event_id if event_id.startswith("order_") else "")
        )
        if not order_id:
            continue
        owner = payload.get("user_id") or ((payload.get("customer_details") or {}).get("customer_id")) or row["customer_id"]
        if owner and str(owner) != str(user_id):
            continue
        entry = orders.setdefault(
            order_id,
            {
                "order_id": order_id,
                "tier": "",
                "tier_label": "",
                "amount": None,
                "currency": "INR",
                "status": "pending",
                "payment_method": "",
                "gateway_environment": "",
                "created_at": float(row["created_at"] or 0),
                "verified_at": None,
            },
        )
        entry["created_at"] = min(entry["created_at"], float(row["created_at"] or entry["created_at"]))
        if payload.get("gateway_environment") and not entry["gateway_environment"]:
            entry["gateway_environment"] = str(payload["gateway_environment"]).upper()
        tier = str(payload.get("tier") or "").lower()
        if not tier and "_pp_" in order_id and user and user["cashfree_order_id"] == order_id:
            tier = str(user["tier"] or "").lower()
        if tier:
            entry["tier"] = tier
            entry["tier_label"] = tier_labels.get(tier, tier.replace("_", " ").title())
        amt = payload.get("amount") or payload.get("order_amount") or order_obj.get("order_amount")
        if amt is not None and entry["amount"] is None:
            entry["amount"] = amt
        curr = payload.get("currency") or payload.get("order_currency") or order_obj.get("order_currency")
        if curr:
            entry["currency"] = str(curr).upper()
        if event_type == "cashfree.order_refunded":
            entry["status"] = "refunded"
        elif event_type == "refund_status_webhook":
            if str((payload.get("refund") or {}).get("refund_status") or "").upper() in {"", "SUCCESS", "PROCESSED", "COMPLETED"}:
                entry["status"] = "refunded"
        elif event_type in {"dispute_created_webhook", "chargeback_webhook", "chargeback_created_webhook"}:
            d_status = str((payload.get("dispute") or {}).get("dispute_status") or payload.get("dispute_status") or "").upper()
            if d_status in {"LOST", "MERCHANT_LOST", "CLOSED_LOST", "CLOSED_CUSTOMER_FAVOR", "CUSTOMER_WON", "CHARGEBACK_LOST", "RESOLVED_CUSTOMER_FAVOR", "ACCEPTED"}:
                entry["status"] = "refunded"
        elif event_type in {"cashfree.order_verified", "cashfree.demo_order_activated", "payment_success_webhook", "cashfree.payment_success_webhook"}:
            if entry["status"] == "pending":
                entry["status"] = "paid"
            entry["verified_at"] = entry["verified_at"] or float(row["created_at"] or 0)
        method = payload.get("payment_method")
        if not method and isinstance(payload.get("payment"), dict):
            for k in ("upi", "card", "netbanking", "wallet", "paylater"):
                if payload["payment"].get(k) is not None:
                    method = k
                    break
        if method and not entry["payment_method"]:
            entry["payment_method"] = str(method)

    if user and user["cashfree_order_id"] and user["cashfree_order_id"] not in orders:
        oid = str(user["cashfree_order_id"])
        tier = str(user["tier"] or "free").lower()
        user_sub_status = str(user["subscription_status"] or "").lower()
        orders[oid] = {
            "order_id": oid,
            "tier": tier,
            "tier_label": tier_labels.get(tier, tier.replace("_", " ").title()),
            "amount": None,
            "currency": "INR",
            "status": "refunded" if user_sub_status == "refunded" else "paid" if user_sub_status == "active" else "pending",
            "payment_method": str(user["payment_method"] or ""),
            "gateway_environment": "",
            "created_at": 0,
            "verified_at": None,
        }

    result = sorted(orders.values(), key=lambda item: float(item.get("verified_at") or item.get("created_at") or 0), reverse=True)
    for item in result:
        if not item["tier_label"] and user:
            t = str(user["tier"] or "free").lower()
            if user["cashfree_order_id"] == item["order_id"]:
                item["tier"] = t
                item["tier_label"] = tier_labels.get(t, t.replace("_", " ").title())
        if user and user["cashfree_order_id"] == item["order_id"]:
            item["expires_at"] = user["subscription_expires_at"]
    return result[:limit]


def get_daily_usage(subject: str, date_str: str | None = None) -> int:
    if not date_str:
        date_str = datetime.date.today().isoformat()
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT count FROM user_usage WHERE subject = ? AND usage_date = ?",
            (subject, date_str)
        ).fetchone()
        return int(row["count"]) if row else 0


def increment_daily_usage(subject: str, date_str: str | None = None) -> int:
    if not date_str:
        date_str = datetime.date.today().isoformat()
    with closing(connect()) as connection:
        connection.execute(
            """
            INSERT INTO user_usage (subject, usage_date, count)
            VALUES (?, ?, 1)
            ON CONFLICT(subject, usage_date) DO UPDATE SET count = count + 1
            """,
            (subject, date_str)
        )
        connection.commit()
        row = connection.execute(
            "SELECT count FROM user_usage WHERE subject = ? AND usage_date = ?",
            (subject, date_str)
        ).fetchone()
        return int(row["count"]) if row else 1


def reserve_daily_usage(subject: str, limit: int | None, date_str: str) -> int | None:
    with closing(connect()) as connection:
        cursor = connection.execute(
            """INSERT INTO user_usage (subject, usage_date, count)
               VALUES (?, ?, 1)
               ON CONFLICT(subject, usage_date) DO UPDATE SET count = count + 1
               WHERE ? IS NULL OR count < ?
               RETURNING count""",
            (subject, date_str, limit, limit),
        )
        row = cursor.fetchone()
        cursor.close()
        connection.commit()
        return int(row["count"]) if row else None


def refund_daily_usage(subject: str, date_str: str) -> None:
    with closing(connect()) as connection:
        connection.execute(
            "UPDATE user_usage SET count = count - 1 WHERE subject = ? AND usage_date = ? AND count > 0",
            (subject, date_str),
        )
        connection.commit()


EDU_EMAIL_PATTERNS = (".edu", ".ac.in", ".edu.in", ".ac.uk", ".ernet.in")


def is_educational_email(email: str | None) -> bool:
    """Detect if an email domain belongs to an educational institution."""
    if not email or "@" not in email:
        return False
    domain = email.split("@")[-1].lower()
    return any(domain.endswith(ext) or f"{ext}." in domain for ext in EDU_EMAIL_PATTERNS)


def check_operation_quota(user_id: str | None, client_ip: str, daily_limit: int = 100) -> tuple[bool, int, str]:
    tier = get_user_tier(user_id)
    if tier in ("pro", "developer", "student_pro", "cyber_cafe", "exam_pass"):
        subject = f"user:{user_id}"
        usage = get_daily_usage(subject)
        return True, usage, tier

    subject = f"user:{user_id}" if user_id else f"ip:{client_ip}"
    usage = get_daily_usage(subject)
    allowed = usage < daily_limit
    return allowed, usage, "free"


def record_billing_event(event_id: str, event_type: str, customer_id: str | None, payload: dict | str) -> None:
    payload_str = payload if isinstance(payload, str) else json.dumps(payload)
    with closing(connect()) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO billing_events (id, event_type, customer_id, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (event_id, event_type, customer_id, payload_str, time.time())
        )
        connection.commit()


def get_billing_event_payload(event_id: str) -> dict | None:
    """Return an audited billing event payload for order/tier reconciliation."""
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT payload FROM billing_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if not row:
            return None
        try:
            value = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None



def create_api_key(user_id: str, name: str = "Default API Key") -> tuple[str, str]:
    key_id = uuid.uuid4().hex
    random_secret = secrets.token_urlsafe(32)
    raw_key = f"sk_live_{random_secret}"
    prefix = raw_key[:12] + "..."
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    with closing(connect()) as connection:
        connection.execute(
            "INSERT INTO api_keys (id, user_id, name, key_prefix, key_hash, created_at, revoked) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (key_id, user_id, name.strip() or "API Key", prefix, key_hash, time.time())
        )
        connection.commit()
    return key_id, raw_key


def list_api_keys(user_id: str) -> list[dict]:
    with closing(connect()) as connection:
        rows = connection.execute(
            "SELECT id, name, key_prefix, created_at, last_used_at, revoked FROM api_keys WHERE user_id = ? AND revoked = 0 ORDER BY created_at DESC",
            (user_id,)
        ).fetchall()
        return [dict(row) for row in rows]


def revoke_api_key(key_id: str, user_id: str) -> bool:
    with closing(connect()) as connection:
        cursor = connection.execute(
            "UPDATE api_keys SET revoked = 1 WHERE id = ? AND user_id = ?",
            (key_id, user_id)
        )
        connection.commit()
        return cursor.rowcount > 0


def verify_api_key(raw_key: str) -> str | None:
    if not raw_key:
        return None
    key_hash = hashlib.sha256(raw_key.strip().encode()).hexdigest()
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT user_id, id FROM api_keys WHERE key_hash = ? AND revoked = 0",
            (key_hash,)
        ).fetchone()
        if not row:
            return None
        try:
            connection.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (time.time(), row["id"]))
            connection.commit()
        except sqlite3.OperationalError:
            pass
        return row["user_id"]


def authenticate(token: str | None) -> str | None:
    if not token:
        return None
    token = token.strip()
    # Support API key format
    if token.startswith("sk_"):
        return verify_api_key(token)

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    last_error: sqlite3.OperationalError | None = None
    for attempt in range(4):
        try:
            with closing(connect()) as connection:
                row = connection.execute(
                    "SELECT user_id, expires_at FROM sessions WHERE token_hash = ?",
                    (token_hash,)
                ).fetchone()
                now = time.time()
                if not row or row["expires_at"] < now:
                    return None
                user_id = row["user_id"]
                # Best-effort sliding extension & presence timestamp: transient SQLite write
                # contention across workers must NEVER invalidate a valid signed-in session (ID 452).
                try:
                    if row["expires_at"] - now < (13 * 24 * 3600):
                        connection.execute(
                            "UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                            (now + (14 * 24 * 3600), token_hash),
                        )
                        connection.commit()
                    user = connection.execute("SELECT last_seen_at FROM users WHERE id = ?", (user_id,)).fetchone()
                    if user and (user["last_seen_at"] or 0) < now - 60:
                        connection.execute(
                            "UPDATE users SET last_seen_at = ? WHERE id = ? AND COALESCE(last_seen_at, 0) < ?",
                            (now, user_id, now - 60),
                        )
                        connection.commit()
                except sqlite3.OperationalError:
                    pass
                return user_id
        except sqlite3.OperationalError as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    if last_error is not None:
        raise last_error
    return None


def create_job(operation: str, user_id: str | None, ttl: int, guest_token: str | None = None) -> tuple[str, str | None]:
    job_id = uuid.uuid4().hex
    if not user_id and not guest_token:
        guest_token = secrets.token_urlsafe(32)
    elif user_id:
        guest_token = None
    with closing(connect()) as connection:
        connection.execute(
            "INSERT INTO jobs (id, user_id, guest_token, operation, status, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job_id, user_id, guest_token, operation, "queued", time.time(), time.time() + ttl)
        )
        connection.commit()
    return job_id, guest_token


def update_job(job_id: str, **values) -> None:
    allowed = {
        key: value
        for key, value in values.items()
        if key in {"status", "progress", "error", "warning", "output_name", "output_size"}
    }
    if not allowed:
        return
    assignments = [f"{key} = ?" for key in allowed]
    params = list(allowed.values())
    if allowed.get("status") == "processing":
        assignments.append("expires_at = MAX(expires_at, ?)")
        params.append(time.time() + 3600)
    with closing(connect()) as connection:
        connection.execute(f"UPDATE jobs SET {', '.join(assignments)} WHERE id = ?", (*params, job_id))
        connection.commit()


def get_job(job_id: str, user_id: str | None = None, guest_token: str | None = None):
    """
    Retrieves a job enforcing tenant isolation:
    - User-owned jobs match only the authenticated user_id.
    - Guest jobs require the matching guest capability token.
    """
    with closing(connect()) as connection:
        job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            return None
        # User-owned jobs are accessible only to the matching authenticated user.
        if job["user_id"]:
            if user_id and job["user_id"] == user_id:
                return job
            return None
        # Guest job: strictly require matching capability token and honor post-download grace window
        if job["guest_token"]:
            if guest_token and secrets.compare_digest(job["guest_token"], guest_token):
                first_dl = job["first_downloaded_at"] if "first_downloaded_at" in job.keys() else None
                if first_dl is not None and (time.time() - float(first_dl)) > 600:
                    return None
                return job
            return None
        # Ownerless legacy rows have no valid principal and must remain inaccessible.
        return None


def consume_guest_job_token(job_id: str, guest_token: str, *, grace_seconds: int = 600) -> bool:
    """Validate guest download access and keep token alive for ``grace_seconds`` (10 min default, ID 570) after first download."""
    if not guest_token:
        return False
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT user_id, guest_token, first_downloaded_at FROM jobs WHERE id = ?",
            (job_id,)
        ).fetchone()
        if not row or row["user_id"] is not None or not row["guest_token"] or not secrets.compare_digest(row["guest_token"], guest_token):
            connection.rollback()
            return False
        first_dl = row["first_downloaded_at"]
        if first_dl is None:
            cursor = connection.execute(
                "UPDATE jobs SET first_downloaded_at = ? WHERE id = ? AND user_id IS NULL AND guest_token = ?",
                (now, job_id, row["guest_token"])
            )
            connection.commit()
            return cursor.rowcount == 1
        if (now - float(first_dl)) <= max(0, int(grace_seconds)):
            connection.rollback()
            return True
        connection.execute(
            "UPDATE jobs SET guest_token = NULL WHERE id = ? AND user_id IS NULL AND guest_token = ?",
            (job_id, row["guest_token"])
        )
        connection.commit()
        return False


def delete_job_record(job_id: str) -> bool:
    """Permanently delete job record from the database."""
    with closing(connect()) as connection:
        c = connection.execute("DELETE FROM jobs WHERE id = ?", (job_id,)).rowcount
        connection.commit()
        return c > 0


def get_job_internal(job_id: str):
    """Internal helper to retrieve job without access control check."""
    with closing(connect()) as connection:
        return connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def delete_expired_jobs(ttl_seconds: int | None = None) -> list[str]:
    """Delete expired jobs and completed/failed history older than the retention window."""
    with closing(connect()) as connection:
        now = time.time()
        cutoff = now - ttl_seconds if ttl_seconds is not None else now
        rows = connection.execute(
            """
            SELECT id FROM jobs
            WHERE (status IN ('completed', 'failed') AND (expires_at < ? OR created_at < ?))
               OR (status NOT IN ('completed', 'failed') AND expires_at < ?)
            """,
            (now, cutoff, now),
        ).fetchall()
        connection.execute(
            """
            DELETE FROM jobs
            WHERE (status IN ('completed', 'failed') AND (expires_at < ? OR created_at < ?))
               OR (status NOT IN ('completed', 'failed') AND expires_at < ?)
            """,
            (now, cutoff, now),
        )
        connection.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        connection.commit()
        return [row["id"] for row in rows]


def compact_database(max_pages: int | None = None) -> dict[str, int | str]:
    """Checkpoint WAL pages and release incremental-vacuumable free pages."""
    with closing(connect()) as connection:
        checkpoint = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        before = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        if max_pages is None:
            connection.execute("PRAGMA incremental_vacuum")
        else:
            connection.execute(f"PRAGMA incremental_vacuum({max(0, int(max_pages))})")
        after = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        connection.commit()
        return {
            "checkpoint": str(tuple(checkpoint) if checkpoint is not None else ""),
            "freelist_before": before,
            "freelist_after": after,
        }


def consume_rate_limit(subject: str, limit: int, window_seconds: int = 60) -> bool:
    now = time.time()
    window_seconds = max(1, int(window_seconds))
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT window_started, request_count FROM rate_limits WHERE subject = ?", (subject,)).fetchone()
        if not row or now - row["window_started"] >= window_seconds:
            connection.execute("INSERT OR REPLACE INTO rate_limits VALUES (?, ?, 1)", (subject, now))
            connection.commit()
            return True
        if row["request_count"] >= limit:
            connection.rollback()
            return False
        connection.execute("UPDATE rate_limits SET request_count = request_count + 1 WHERE subject = ?", (subject,))
        connection.commit()
        return True


# ----------------------------------------------------------------------
# Developer Public REST API Quotas & Idempotency
# ----------------------------------------------------------------------

def _utc_midnight_timestamp() -> int:
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    tomorrow_utc = now_utc.date() + datetime.timedelta(days=1)
    reset_dt = datetime.datetime.combine(tomorrow_utc, datetime.time.min, tzinfo=datetime.timezone.utc)
    return int(reset_dt.timestamp())


def _utc_today_str() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def get_developer_api_usage(user_id: str) -> dict:
    today_str = _utc_today_str()
    subject_api = f"dev_api:{user_id}"
    subject_ai = f"dev_ai:{user_id}"

    calls_used = get_daily_usage(subject_api, today_str)
    ai_used = get_daily_usage(subject_ai, today_str)

    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT COUNT(*) as count FROM jobs WHERE user_id = ? AND status IN ('queued', 'processing')",
            (user_id,)
        ).fetchone()
        active_jobs = int(row["count"]) if row else 0

    reset_ts = _utc_midnight_timestamp()
    reset_iso = datetime.datetime.fromtimestamp(reset_ts, tz=datetime.timezone.utc).isoformat()

    return {
        "user_id": user_id,
        "daily_limit": FREE_API_CALLS_PER_DAY,
        "calls_used": calls_used,
        "calls_remaining": max(0, FREE_API_CALLS_PER_DAY - calls_used),
        "ai_limit": FREE_AI_CALLS_PER_DAY,
        "ai_used": ai_used,
        "ai_remaining": max(0, FREE_AI_CALLS_PER_DAY - ai_used),
        "max_file_size_mb": FREE_MAX_FILE_SIZE_MB,
        "concurrent_jobs_limit": FREE_CONCURRENT_JOBS,
        "active_jobs": active_jobs,
        "reset_time_utc": reset_iso,
        "reset_timestamp": reset_ts,
    }


def check_and_consume_developer_quota(user_id: str, is_ai: bool = False, file_size_bytes: int = 0) -> tuple[bool, str | None, dict]:
    usage = get_developer_api_usage(user_id)

    # 1. File size enforcement
    max_bytes = usage["max_file_size_mb"] * 1024 * 1024
    if file_size_bytes > max_bytes:
        return False, f"File size exceeds the developer API sandbox limit of {usage['max_file_size_mb']} MB.", usage

    # 2. Concurrent jobs enforcement
    if usage["active_jobs"] >= usage["concurrent_jobs_limit"]:
        return False, f"Concurrent job limit ({usage['concurrent_jobs_limit']}) reached. Please wait for running jobs to finish.", usage

    # 3. Overall daily call limit
    if usage["calls_remaining"] <= 0:
        return False, f"Daily API allowance ({usage['daily_limit']} calls/day) exceeded. Limit resets at {usage['reset_time_utc']}.", usage

    # 4. AI-assisted call cap (nested within total calls)
    if is_ai and usage["ai_remaining"] <= 0:
        return False, f"Daily AI-assisted operation cap ({usage['ai_limit']} AI calls/day) reached. Limit resets at {usage['reset_time_utc']}.", usage

    # Consume quota atomically
    today_str = _utc_today_str()
    increment_daily_usage(f"dev_api:{user_id}", today_str)
    if is_ai:
        increment_daily_usage(f"dev_ai:{user_id}", today_str)

    updated_usage = get_developer_api_usage(user_id)
    return True, None, updated_usage


def refund_developer_quota(user_id: str, is_ai: bool = False) -> None:
    today_str = _utc_today_str()
    with closing(connect()) as connection:
        connection.execute(
            "UPDATE user_usage SET count = MAX(0, count - 1) WHERE subject = ? AND usage_date = ?",
            (f"dev_api:{user_id}", today_str)
        )
        if is_ai:
            connection.execute(
                "UPDATE user_usage SET count = MAX(0, count - 1) WHERE subject = ? AND usage_date = ?",
                (f"dev_ai:{user_id}", today_str)
            )
        connection.commit()


def get_idempotent_job(key: str, user_id: str) -> str | None:
    if not key:
        return None
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT job_id, expires_at FROM idempotency_keys WHERE key = ? AND user_id = ?",
            (key.strip(), user_id)
        ).fetchone()
        if row and row["expires_at"] > time.time():
            return row["job_id"]
        if row:
            connection.execute("DELETE FROM idempotency_keys WHERE key = ?", (key.strip(),))
            connection.commit()
    return None


def record_idempotent_job(key: str, user_id: str, job_id: str, ttl: int = 86400) -> None:
    if not key:
        return
    with closing(connect()) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO idempotency_keys (key, user_id, job_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (key.strip(), user_id, job_id, time.time(), time.time() + ttl)
        )
        connection.commit()


def get_app_job_submission(key: str, subject: str) -> dict | None:
    """Look up a replay-safe app job submission; raw idempotency keys are never stored."""
    if not key:
        return None
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    now = time.time()
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT key_hash, subject, job_id, guest_token, expires_at "
            "FROM app_job_submission_keys WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        if row and row["expires_at"] <= now:
            connection.execute("DELETE FROM app_job_submission_keys WHERE key_hash = ?", (key_hash,))
            connection.commit()
            return None
        if not row:
            return None
        if not hmac.compare_digest(str(row["subject"]), str(subject)):
            return {"key_conflict": True}
        return dict(row)


def record_app_job_submission(key: str, subject: str, job_id: str, guest_token: str | None,
                              ttl: int = 86400) -> bool:
    """Atomically claim an idempotency key for an app job, including guest jobs."""
    if not key:
        return False
    now = time.time()
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    with closing(connect()) as connection:
        connection.execute("DELETE FROM app_job_submission_keys WHERE expires_at <= ?", (now,))
        cursor = connection.execute(
            "INSERT OR IGNORE INTO app_job_submission_keys "
            "(key_hash, subject, job_id, guest_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (key_hash, subject, job_id, guest_token, now, now + ttl),
        )
        connection.commit()
        return cursor.rowcount == 1


def delete_app_job_submission(key: str) -> None:
    if not key:
        return
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    with closing(connect()) as connection:
        connection.execute("DELETE FROM app_job_submission_keys WHERE key_hash = ?", (key_hash,))
        connection.commit()


# ---------------------------------------------------------------------------
# Admin-only analytics functions
# ---------------------------------------------------------------------------

def admin_get_analytics() -> dict:
    """Return aggregate statistics for the admin dashboard."""
    dt = __import__("datetime")
    today = dt.datetime.now(dt.timezone.utc).date()
    today_str = today.isoformat()
    today_start = dt.datetime.combine(today, dt.time.min, tzinfo=dt.timezone.utc).timestamp()
    with closing(connect()) as connection:
        total_users = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        tier_rows = connection.execute(
            "SELECT tier, COUNT(*) AS cnt FROM users GROUP BY tier"
        ).fetchall()
        tier_counts: dict[str, int] = {r["tier"]: r["cnt"] for r in tier_rows}

        today_active = connection.execute(
            "SELECT COUNT(DISTINCT subject) FROM user_usage WHERE usage_date = ?",
            (today_str,)
        ).fetchone()[0]

        new_7d = connection.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?",
            (time.time() - 7 * 86400,)
        ).fetchone()[0]

        total_jobs = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        jobs_today = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE created_at >= ?",
            (today_start,)
        ).fetchone()[0]

        total_waitlist = connection.execute("SELECT COUNT(*) FROM app_waitlist").fetchone()[0]

    pro_only_users = tier_counts.get("pro", 0) + tier_counts.get("student_pro", 0) + tier_counts.get("exam_pass", 0)
    all_in_one_users = tier_counts.get("cyber_cafe", 0)
    dev_only_users = tier_counts.get("developer", 0) + tier_counts.get("dev", 0)
    return {
        "total_users": total_users,
        "tier_breakdown": tier_counts,
        "pro_users": pro_only_users + all_in_one_users,
        "pro_only_users": pro_only_users,
        "all_in_one_users": all_in_one_users,
        "exam_pass_users": tier_counts.get("exam_pass", 0),
        "dev_users": dev_only_users + all_in_one_users,
        "dev_only_users": dev_only_users,
        "free_users": tier_counts.get("free", 0),
        "today_active": today_active,
        "new_signups_7d": new_7d,
        "total_jobs": total_jobs,
        "jobs_today": jobs_today,
        "total_waitlist": total_waitlist,
    }


def admin_get_all_users(limit: int = 500) -> list[dict]:
    """Return all registered users with basic profile data."""
    with closing(connect()) as connection:
        rows = connection.execute(
            """SELECT u.id, u.email, u.tier, u.created_at, u.subscription_status, u.last_seen_at,
                      MAX(
                          COALESCE(u.last_seen_at, 0),
                          COALESCE((SELECT MAX(a.created_at) FROM audit_logs a
                                    WHERE a.email = u.email AND a.event_type IN ('login_success', 'signup_success')), 0),
                          COALESCE((SELECT MAX(j.created_at) FROM jobs j WHERE j.user_id = u.id), 0)
                      ) AS last_active_at,
                      (SELECT MAX(uu.usage_date) FROM user_usage uu
                       WHERE uu.subject = 'user:' || u.id AND uu.count > 0) AS last_active_date
               FROM users u ORDER BY u.created_at DESC LIMIT ?""",
            (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def admin_update_user_access(user_id: str, actor: str, client_ip: str, tier: str | None = None) -> bool:
    if tier is not None and tier not in ("free", *PAID_TIERS):
        raise ValueError("Unknown plan.")
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        user = connection.execute("SELECT email, tier FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            return False
        if tier is None:
            connection.execute(
                """DELETE FROM user_usage WHERE subject = ? AND usage_date = ?
                   OR subject IN (?, ?) AND usage_date = ?""",
                (f"user:{user_id}", datetime.date.today().isoformat(),
                 f"dev_api:{user_id}", f"dev_ai:{user_id}", _utc_today_str()),
            )
            event = "admin_usage_reset"
            details = f"{actor} reset today's web and API usage."
        else:
            expiration = now + 86400 if tier == "exam_pass" else None
            connection.execute(
                "UPDATE users SET tier = ?, subscription_status = ?, subscription_expires_at = ? WHERE id = ?",
                (tier, "inactive" if tier == "free" else "active", expiration, user_id),
            )
            event = "admin_plan_changed"
            details = f"{actor} changed plan from {user['tier']} to {tier}."
        connection.execute(
            """INSERT INTO audit_logs (id, event_type, user_id, email, ip_address, details, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (uuid.uuid4().hex, event, user_id, user["email"], client_ip, details, now),
        )
        connection.commit()
    return True


def admin_get_waitlist(limit: int = 1000) -> list[dict]:
    """Return all waitlist entries ordered by signup time."""
    with closing(connect()) as connection:
        rows = connection.execute(
            "SELECT id, email, platform, created_at, ip_address FROM app_waitlist ORDER BY created_at ASC LIMIT ?",
            (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Admin Multi-Factor & Superadmin Session Management (Hammad's Plan IDs 458-460)
# ---------------------------------------------------------------------------

def summarize_device_name(user_agent: str | None) -> str:
    """Derive a compact human-readable browser + OS device label from a User-Agent string."""
    ua = re.sub(r"[\x00-\x1f\x7f]+", " ", str(user_agent or "")).strip()
    if not ua:
        return "Unknown device"
    if "Edg/" in ua or "EdgA/" in ua or "EdgiOS/" in ua:
        browser = "Edge"
    elif "OPR/" in ua or "Opera" in ua:
        browser = "Opera"
    elif "SamsungBrowser/" in ua:
        browser = "Samsung Internet"
    elif "Firefox/" in ua or "FxiOS/" in ua:
        browser = "Firefox"
    elif "Chrome/" in ua or "CriOS/" in ua:
        browser = "Chrome"
    elif "Safari/" in ua:
        browser = "Safari"
    elif "curl/" in ua.lower():
        browser = "curl"
    elif "python" in ua.lower() or "httpx" in ua.lower() or "testclient" in ua.lower():
        browser = "API Client"
    else:
        browser = "Browser"

    if "iPhone" in ua:
        platform = "iPhone"
    elif "iPad" in ua:
        platform = "iPad"
    elif "Android" in ua:
        platform = "Android"
    elif "Windows" in ua:
        platform = "Windows"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        platform = "macOS"
    elif "CrOS" in ua:
        platform = "ChromeOS"
    elif "Linux" in ua:
        platform = "Linux"
    else:
        platform = "Device"
    return f"{browser} on {platform}"[:80]


def _admin_ip_key(client_ip: str | None) -> str:
    """Canonicalize the proxy-verified client address for an admin attempt bucket."""
    try:
        return ipaddress.ip_address((client_ip or "").strip()).compressed
    except ValueError:
        return "unknown"


def get_admin_auth_gate_state(client_ip: str = "unknown") -> dict:
    """Return whether 3 consecutive failed admin attempts now require superadmin email verification."""
    ip_key = _admin_ip_key(client_ip)
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT failed_attempts, verification_required FROM admin_auth_attempts WHERE client_ip = ?",
            (ip_key,),
        ).fetchone()
    failed = int(row["failed_attempts"]) if row else 0
    verification_required = bool(row and (int(row["verification_required"] or 0) > 0 or failed >= 3))
    return {
        "locked": False,
        "remaining_seconds": 0.0,
        "verification_required": verification_required,
        "failed_attempts": failed,
        "attempts_remaining": 0 if verification_required else max(0, 3 - failed),
    }


def get_admin_lockout_remaining(client_ip: str = "unknown") -> float:
    """The 24-hour admin lockout was removed per Hammad's Plan (ID 459); always returns zero."""
    return 0.0


def record_admin_failed_attempt(client_ip: str = "unknown") -> tuple[int, bool]:
    """Record a failed attempt; require superadmin email verification after every 3 failures."""
    now = time.time()
    ip_key = _admin_ip_key(client_ip)
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT failed_attempts, verification_required FROM admin_auth_attempts WHERE client_ip = ?",
            (ip_key,),
        ).fetchone()
        if row and int(row["verification_required"] or 0) > 0:
            current_attempts = max(3, int(row["failed_attempts"]))
            verification_required = True
        else:
            prev = int(row["failed_attempts"]) if row else 0
            current_attempts = prev + 1
            verification_required = current_attempts >= 3
        connection.execute(
            """INSERT INTO admin_auth_attempts (client_ip, failed_attempts, locked_until, last_attempt_at, verification_required)
               VALUES (?, ?, 0, ?, ?)
               ON CONFLICT(client_ip) DO UPDATE SET
                   failed_attempts = excluded.failed_attempts,
                   locked_until = 0,
                   last_attempt_at = excluded.last_attempt_at,
                   verification_required = excluded.verification_required""",
            (ip_key, current_attempts, now, 1 if verification_required else 0),
        )
        if verification_required:
            connection.execute("DELETE FROM admin_challenges WHERE client_ip = ?", (ip_key,))
            connection.execute("DELETE FROM admin_code_challenges WHERE client_ip = ?", (ip_key,))
        connection.commit()
    return current_attempts, verification_required


def reset_admin_failed_attempts(client_ip: str = "unknown") -> None:
    """Clear the source address's failure counter after email OTP recovery or full MFA succeeds."""
    ip_key = _admin_ip_key(client_ip)
    with closing(connect()) as connection:
        connection.execute(
            "DELETE FROM admin_auth_attempts WHERE client_ip = ?",
            (ip_key,),
        )
        connection.execute("DELETE FROM admin_recovery_challenges WHERE client_ip = ?", (ip_key,))
        connection.commit()


def _admin_otp_digest(otp_code: str) -> str:
    """Key the low-entropy OTP digest so a DB-only copy cannot be brute-forced offline."""
    pepper = os.getenv("PAPERPLANE_ADMIN_KEY", "").strip() or SESSION_SECRET_KEY
    return hmac.new(
        pepper.encode("utf-8"),
        str(otp_code).strip().encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def set_admin_recovery_otp(otp_code: str, client_ip: str, expires_in: int = 600) -> str:
    challenge_id = secrets.token_urlsafe(32)
    now = time.time()
    ip_key = _admin_ip_key(client_ip)
    with closing(connect()) as connection:
        connection.execute("DELETE FROM admin_recovery_challenges WHERE expires_at <= ?", (now,))
        connection.execute(
            """INSERT INTO admin_recovery_challenges (id, client_ip, otp_hash, expires_at, attempts)
               VALUES (?, ?, ?, ?, 0)
               ON CONFLICT(client_ip) DO UPDATE SET
                   id = excluded.id, otp_hash = excluded.otp_hash,
                   expires_at = excluded.expires_at, attempts = 0""",
            (challenge_id, ip_key, _admin_otp_digest(otp_code), now + expires_in),
        )
        connection.commit()
    return challenge_id


def _normalize_admin_otp(otp_code: str | None) -> str:
    return re.sub(r"[\s\-]+", "", str(otp_code or "")).strip()


def verify_admin_recovery_otp(otp_code: str, challenge_id: str, client_ip: str) -> bool:
    clean_otp = _normalize_admin_otp(otp_code)
    clean_challenge = str(challenge_id or "").strip()
    if not re.fullmatch(r"[0-9]{6}", clean_otp) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", clean_challenge):
        return False
    ip_key = _admin_ip_key(client_ip)
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT client_ip, otp_hash, attempts FROM admin_recovery_challenges
               WHERE id = ? AND expires_at > ?""",
            (clean_challenge, now),
        ).fetchone()
        if not row:
            return False
        verified = hmac.compare_digest(row["otp_hash"], _admin_otp_digest(clean_otp))
        if verified or int(row["attempts"] or 0) >= 2:
            connection.execute("DELETE FROM admin_recovery_challenges WHERE id = ?", (clean_challenge,))
        else:
            connection.execute("UPDATE admin_recovery_challenges SET attempts = attempts + 1 WHERE id = ?", (clean_challenge,))
        if verified:
            connection.execute("DELETE FROM admin_auth_attempts WHERE client_ip IN (?, ?)", (ip_key, row["client_ip"]))
        connection.commit()
        return verified


def set_admin_pending_otp(otp_code: str, email: str, client_ip: str, expires_in: int = 600) -> str:
    challenge_id = secrets.token_urlsafe(32)
    clean_otp = _normalize_admin_otp(otp_code)
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("DELETE FROM admin_challenges WHERE expires_at <= ?", (now,))
        connection.execute(
            """INSERT INTO admin_challenges (id, email, client_ip, otp_hash, expires_at, attempts)
               VALUES (?, ?, ?, ?, ?, 0)
               ON CONFLICT(email, client_ip) DO UPDATE SET
                   id = excluded.id, otp_hash = excluded.otp_hash,
                   expires_at = excluded.expires_at, attempts = 0""",
            (challenge_id, email, _admin_ip_key(client_ip), _admin_otp_digest(clean_otp), now + expires_in),
        )
        connection.commit()
    return challenge_id


def clear_admin_pending_otp(challenge_id: str) -> None:
    with closing(connect()) as connection:
        connection.execute("DELETE FROM admin_challenges WHERE id = ?", (challenge_id,))
        connection.commit()


def verify_admin_otp(otp_code: str, challenge_id: str, client_ip: str) -> str | None:
    clean_otp = _normalize_admin_otp(otp_code)
    clean_challenge = str(challenge_id or "").strip()
    if not re.fullmatch(r"[0-9]{6}", clean_otp) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", clean_challenge):
        return None
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT email, client_ip, otp_hash, attempts FROM admin_challenges
               WHERE id = ? AND expires_at > ?""",
            (clean_challenge, time.time()),
        ).fetchone()
        if not row:
            return None
        verified = hmac.compare_digest(row["otp_hash"], _admin_otp_digest(clean_otp))
        if verified or int(row["attempts"] or 0) >= 2:
            connection.execute("DELETE FROM admin_challenges WHERE id = ?", (clean_challenge,))
        else:
            connection.execute("UPDATE admin_challenges SET attempts = attempts + 1 WHERE id = ?", (clean_challenge,))
        connection.commit()
        return row["email"] if verified else None


def get_admin_challenge_ip(challenge_id: str) -> str | None:
    """Return the originating IP bucket stored for an admin challenge, if any."""
    clean_challenge = str(challenge_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", clean_challenge):
        return None
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT client_ip FROM admin_challenges WHERE id = ?",
            (clean_challenge,),
        ).fetchone()
    return row["client_ip"] if row else None


def create_admin_code_challenge(email: str, client_ip: str, expires_in: int = 300) -> str:
    """Create a post-OTP single-session challenge requiring the Admin Secret Code."""
    challenge_id = secrets.token_urlsafe(32)
    now = time.time()
    ip_key = _admin_ip_key(client_ip)
    with closing(connect()) as connection:
        connection.execute("DELETE FROM admin_code_challenges WHERE expires_at <= ?", (now,))
        connection.execute("DELETE FROM admin_code_challenges WHERE email = ? AND client_ip = ?", (email, ip_key))
        connection.execute(
            "INSERT INTO admin_code_challenges (id, email, client_ip, expires_at) VALUES (?, ?, ?, ?)",
            (challenge_id, email, ip_key, now + expires_in),
        )
        connection.commit()
    return challenge_id


def get_admin_code_challenge(challenge_id: str, client_ip: str) -> str | None:
    clean_challenge = str(challenge_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", clean_challenge):
        return None
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT email FROM admin_code_challenges WHERE id = ? AND expires_at > ?",
            (clean_challenge, time.time()),
        ).fetchone()
    return row["email"] if row else None


def consume_admin_code_challenge(challenge_id: str, client_ip: str) -> str | None:
    clean_challenge = str(challenge_id or "").strip()
    email = get_admin_code_challenge(clean_challenge, client_ip)
    if email:
        with closing(connect()) as connection:
            connection.execute("DELETE FROM admin_code_challenges WHERE id = ?", (clean_challenge,))
            connection.commit()
    return email


def create_admin_session(
    email: str,
    client_ip: str = "unknown",
    ttl_seconds: int = 14400,
    user_agent: str = "",
    device_name: str = "",
) -> str:
    token = secrets.token_hex(32)
    now = time.time()
    clean_ua = re.sub(r"[\x00-\x1f\x7f]+", " ", str(user_agent or "")).strip()[:300]
    clean_device = (str(device_name or "").strip() or summarize_device_name(clean_ua))[:80]
    with closing(connect()) as connection:
        connection.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
        connection.execute(
            """INSERT INTO admin_sessions (id, token_hash, email, client_ip, user_agent, device_name, created_at, last_active_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (uuid.uuid4().hex, hashlib.sha256(token.encode()).hexdigest(), email,
             _admin_ip_key(client_ip), clean_ua, clean_device, now, now, now + ttl_seconds),
        )
        connection.commit()
    return token


def get_admin_session(token: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        return None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with closing(connect()) as connection:
        row = connection.execute(
            """SELECT id, email, client_ip, device_name, user_agent, created_at,
                      COALESCE(last_active_at, created_at) AS last_active_at, expires_at
               FROM admin_sessions
               WHERE token_hash = ? AND expires_at > ?""",
            (token_hash, now),
        ).fetchone()
        if row and (now - float(row["last_active_at"] or row["created_at"] or 0)) >= 30:
            connection.execute(
                "UPDATE admin_sessions SET last_active_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            connection.commit()
    return dict(row) if row else None


def list_admin_sessions() -> list[dict]:
    with closing(connect()) as connection:
        rows = connection.execute(
            """SELECT id, email, client_ip, COALESCE(NULLIF(device_name, ''), 'Unknown device') AS device_name,
                      created_at, COALESCE(last_active_at, created_at) AS last_active_at, expires_at
               FROM admin_sessions
               WHERE expires_at > ? ORDER BY created_at DESC""",
            (time.time(),),
        ).fetchall()
    return [dict(row) for row in rows]


def revoke_admin_session(session_id: str) -> bool:
    with closing(connect()) as connection:
        changed = connection.execute("DELETE FROM admin_sessions WHERE id = ?", (session_id,)).rowcount
        connection.commit()
    return bool(changed)


def admin_get_extended_analytics() -> dict:
    """Return comprehensive analytics, time-series signup trends, and platform metrics."""
    dt = __import__("datetime")
    today = dt.datetime.now(dt.timezone.utc).date()
    today_str = today.isoformat()
    today_start = dt.datetime.combine(today, dt.time.min, tzinfo=dt.timezone.utc).timestamp()
    now = time.time()
    with closing(connect()) as connection:
        total_users = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        tier_rows = connection.execute(
            "SELECT tier, COUNT(*) AS cnt FROM users GROUP BY tier"
        ).fetchall()
        tier_counts: dict[str, int] = {r["tier"]: r["cnt"] for r in tier_rows}

        today_active = connection.execute(
            "SELECT COUNT(DISTINCT subject) FROM user_usage WHERE usage_date = ?",
            (today_str,)
        ).fetchone()[0]

        new_7d = connection.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?",
            (now - 7 * 86400,)
        ).fetchone()[0]

        total_jobs = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        jobs_today = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE created_at >= ?",
            (today_start,)
        ).fetchone()[0]

        total_waitlist = connection.execute("SELECT COUNT(*) FROM app_waitlist").fetchone()[0]

        # 14-day signup trend
        days_trend = []
        for d in range(13, -1, -1):
            day_start = now - (d + 1) * 86400
            day_end = now - d * 86400
            day_dt = __import__("datetime").datetime.fromtimestamp(day_end, __import__("datetime").timezone.utc)
            day_label = day_dt.strftime("%d %b")
            cnt = connection.execute(
                "SELECT COUNT(*) FROM users WHERE created_at >= ? AND created_at < ?",
                (day_start, day_end)
            ).fetchone()[0]
            days_trend.append({"date": day_label, "count": cnt})

        # Waitlist platform breakdown
        plat_rows = connection.execute(
            "SELECT platform, COUNT(*) as cnt FROM app_waitlist GROUP BY platform ORDER BY cnt DESC"
        ).fetchall()
        waitlist_platforms = [{"platform": r["platform"], "count": r["cnt"]} for r in plat_rows]

        # Top Job operations
        op_rows = connection.execute(
            "SELECT operation, COUNT(*) as cnt FROM jobs GROUP BY operation ORDER BY cnt DESC LIMIT 6"
        ).fetchall()
        top_operations = [{"operation": r["operation"], "count": r["cnt"]} for r in op_rows]

        # Recent audit logs (25 events per page for initial dashboard view)
        total_audits_count = int(connection.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] or 0)
        audit_rows = connection.execute(
            "SELECT event_type, email, ip_address, created_at, details FROM audit_logs ORDER BY created_at DESC LIMIT 25"
        ).fetchall()
        recent_audits = [dict(r) for r in audit_rows]

    pro_only_users = tier_counts.get("pro", 0) + tier_counts.get("student_pro", 0) + tier_counts.get("exam_pass", 0)
    all_in_one_users = tier_counts.get("cyber_cafe", 0)
    dev_only_users = tier_counts.get("developer", 0) + tier_counts.get("dev", 0)
    return {
        "total_users": total_users,
        "tier_breakdown": tier_counts,
        "pro_users": pro_only_users + all_in_one_users,
        "pro_only_users": pro_only_users,
        "all_in_one_users": all_in_one_users,
        "exam_pass_users": tier_counts.get("exam_pass", 0),
        "dev_users": dev_only_users + all_in_one_users,
        "dev_only_users": dev_only_users,
        "free_users": tier_counts.get("free", 0),
        "today_active": today_active,
        "new_signups_7d": new_7d,
        "total_jobs": total_jobs,
        "jobs_today": jobs_today,
        "total_waitlist": total_waitlist,
        "days_trend": days_trend,
        "waitlist_platforms": waitlist_platforms,
        "top_operations": top_operations,
        "recent_audits": recent_audits,
        "total_audits_count": total_audits_count,
    }


def admin_get_user_job_ids(user_id: str) -> list[str]:
    with closing(connect()) as connection:
        rows = connection.execute("SELECT id FROM jobs WHERE user_id = ?", (user_id.strip(),)).fetchall()
    return [str(row["id"]) for row in rows]


def _redact_billing_payload(raw_payload: str | None) -> str:
    """Keep amounts/order references for accounting while removing user PII."""
    try:
        value = json.loads(raw_payload or "{}")
    except (TypeError, ValueError):
        return json.dumps({"redacted": True}, separators=(",", ":"))
    private_keys = {
        "email", "customer_email", "customer_name", "customer_id", "user_id",
        "name", "phone", "customer_phone", "customer_details", "billing_address",
    }

    def scrub(item):
        if isinstance(item, dict):
            return {
                key: scrub(child)
                for key, child in item.items()
                if key.lower() not in private_keys and not key.lower().endswith("_email")
            }
        if isinstance(item, list):
            return [scrub(child) for child in item]
        return item

    return json.dumps(scrub(value), separators=(",", ":"), ensure_ascii=False)


def _delete_user_rows(connection: sqlite3.Connection, user_id: str, email: str, payment_customer_id: str | None) -> list[str]:
    job_ids = [str(row["id"]) for row in connection.execute("SELECT id FROM jobs WHERE user_id = ?", (user_id,))]
    active_jobs = connection.execute(
        "SELECT COUNT(*) FROM jobs WHERE user_id = ? AND lower(status) IN ('queued', 'processing')",
        (user_id,),
    ).fetchone()[0]
    if active_jobs:
        raise ValueError("This account has active jobs. Retry deletion after processing finishes.")
    customer_ids = {user_id}
    if payment_customer_id:
        customer_ids.add(str(payment_customer_id))

    connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM api_keys WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM jobs WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM user_usage WHERE subject = ? OR subject LIKE ?", (user_id, f"%:{user_id}"))
    connection.execute("DELETE FROM email_otps WHERE lower(email) = lower(?)", (email,))
    connection.execute("DELETE FROM email_otp_attempt_limits WHERE lower(email) = lower(?)", (email,))
    connection.execute("DELETE FROM email_otp_resend_state WHERE lower(email) = lower(?)", (email,))
    connection.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM idempotency_keys WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM app_job_submission_keys WHERE subject = ? OR subject LIKE ?", (user_id, f"%:{user_id}"))
    connection.execute("DELETE FROM app_waitlist WHERE lower(email) = lower(?)", (email,))
    connection.execute(
        "DELETE FROM user_feedbacks WHERE user_id = ? OR lower(email) = lower(?)",
        (user_id, email),
    )
    connection.execute(
        "DELETE FROM support_tickets WHERE user_id = ? OR lower(email) = lower(?)",
        (user_id, email),
    )
    connection.execute(
        """UPDATE audit_logs SET user_id = NULL, email = NULL, ip_address = NULL,
                  user_agent = NULL, details = 'Associated account removed'
           WHERE user_id = ? OR lower(email) = lower(?)""",
        (user_id, email),
    )

    event_rows = connection.execute(
        "SELECT id, customer_id, payload FROM billing_events WHERE customer_id IN (?, ?) OR payload LIKE ? OR payload LIKE ?",
        (user_id, payment_customer_id or "", f"%{user_id}%", f"%{email}%"),
    ).fetchall()
    for event in event_rows:
        customer_id = event["customer_id"]
        if customer_id in customer_ids:
            customer_id = None
        connection.execute(
            "UPDATE billing_events SET customer_id = ?, payload = ? WHERE id = ?",
            (customer_id, _redact_billing_payload(event["payload"]), event["id"]),
        )

    connection.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return job_ids


def _delete_user_by_id(
    user_id: str,
    *,
    protected_emails: set[str] | None = None,
    job_ids_out: list[str] | None = None,
) -> bool:
    """Shared transactional account deletion helper for self-delete and admin actions."""
    clean_id = user_id.strip()
    protected = {email.strip().lower() for email in (protected_emails or set()) if email.strip()}
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        user = connection.execute(
            "SELECT id, email, payment_customer_id FROM users WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if not user:
            connection.rollback()
            return False
        if protected and user["email"].strip().lower() in protected:
            connection.rollback()
            raise ValueError("This protected owner account cannot be deleted.")
        job_ids = _delete_user_rows(connection, clean_id, user["email"], user["payment_customer_id"])
        connection.commit()
    if job_ids_out is not None:
        job_ids_out.extend(job_ids)
    return True


def delete_user_account(user_id: str, job_ids_out: list[str] | None = None) -> bool:
    """Delete an authenticated user's own account and wipe/anonymize associated rows."""
    return _delete_user_by_id(user_id, protected_emails=None, job_ids_out=job_ids_out)


def admin_delete_user(
    user_id: str,
    protected_emails: set[str] | None = None,
    job_ids_out: list[str] | None = None,
) -> bool:
    """Delete a user transactionally while anonymizing retained financial/audit records."""
    return _delete_user_by_id(
        user_id,
        protected_emails=protected_emails or set(),
        job_ids_out=job_ids_out,
    )


def _admin_probe_candidates(connection: sqlite3.Connection, protected_emails: set[str]) -> list[dict]:
    """Return only addresses with explicit test markers or reserved test domains.

    Provider domains and generic example.com addresses are deliberately not
    sufficient evidence: real users can sign up with any of those domains.
    """
    explicit_marker = re.compile(r"(?:^|[._+-])(?:test|probe)(?:[._+-]|\d|$)", re.IGNORECASE)
    rows = connection.execute(
        "SELECT id, email FROM users ORDER BY email COLLATE NOCASE",
    ).fetchall()
    candidates = []
    for row in rows:
        email = str(row["email"]).strip().lower()
        local_part, _, domain = email.rpartition("@")
        reserved_test_domain = domain == "test" or domain.endswith((".test", ".invalid"))
        if email in protected_emails or not (reserved_test_domain or explicit_marker.search(local_part)):
            continue
        candidates.append({"id": str(row["id"]), "email": str(row["email"])})
    return candidates


def admin_cleanup_probe_accounts(
    *, confirm: bool = False, candidate_ids: list[str] | None = None,
    protected_emails: set[str] | None = None,
) -> dict:
    """Preview explicitly marked test users; delete only confirmed candidate IDs."""
    protected = {email.strip().lower() for email in (protected_emails or set()) if email.strip()}
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        candidates = _admin_probe_candidates(connection, protected)
        if not confirm:
            connection.rollback()
            return {"preview": True, "deleted_count": 0, "candidates": candidates}

        requested = {str(item).strip() for item in (candidate_ids or []) if str(item).strip()}
        eligible = {item["id"]: item["email"] for item in candidates}
        selected = [item for item in requested if item in eligible]
        if len(selected) != len(requested):
            connection.rollback()
            raise ValueError("The candidate list changed. Review the latest preview before confirming cleanup.")
        deleted_jobs: list[str] = []
        for uid in selected:
            deleted_jobs.extend(_delete_user_rows(connection, uid, eligible[uid], None))
        connection.commit()
    return {"preview": False, "deleted_count": len(selected), "deleted_ids": selected, "job_ids": deleted_jobs}


def add_user_feedback(email: str, rating: int, category: str, message: str, user_id: str | None = None, ip_address: str = "") -> dict:
    """Records user feedback from the website feedback widget."""
    feed_id = uuid.uuid4().hex
    clean_email = email.strip().lower()
    clean_cat = category.strip().lower() if category else "general"
    clean_msg = message.strip()
    if not isinstance(rating, int) or isinstance(rating, bool) or not 1 <= rating <= 5:
        raise ValueError("Rating must be an integer from 1 to 5.")
    if clean_cat not in {"general", "suggestion", "bug"}:
        raise ValueError("Feedback category is not supported.")
    if not clean_msg or len(clean_msg) > 1000:
        raise ValueError("Feedback message must contain 1 to 1000 characters.")
    if len(clean_email) > 254:
        raise ValueError("Feedback email is too long.")
    clean_rating = rating
    now = time.time()

    with closing(connect()) as connection:
        connection.execute(
            """INSERT INTO user_feedbacks (id, user_id, email, rating, category, message, ip_address, created_at, resolved)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (feed_id, user_id, clean_email, clean_rating, clean_cat, clean_msg, ip_address, now)
        )
        connection.commit()
    return {"id": feed_id, "status": "recorded"}


def admin_get_feedbacks(limit: int = 100) -> list[dict]:
    """Retrieves user feedbacks ordered by newest first."""
    with closing(connect()) as connection:
        rows = connection.execute(
            "SELECT id, user_id, email, rating, category, message, ip_address, created_at, resolved FROM user_feedbacks ORDER BY created_at DESC LIMIT ?",
            (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def admin_delete_feedback(feedback_id: str) -> bool:
    """Deletes or dismisses a user feedback item."""
    with closing(connect()) as connection:
        res = connection.execute("DELETE FROM user_feedbacks WHERE id = ?", (feedback_id.strip(),))
        connection.commit()
        return res.rowcount > 0


SUPPORT_TICKET_CATEGORIES = frozenset({
    "billing_payment",
    "account_otp",
    "bug_tool",
    "ai_issue",
    "feature_request",
    "general",
})


def create_support_ticket(
    email: str,
    category: str,
    subject: str,
    message: str,
    user_id: str | None = None,
    order_id: str = "",
    page_context: dict | None = None,
    ip_address: str = "",
) -> dict:
    clean_email = str(email or "").strip().lower()
    clean_cat = str(category or "general").strip().lower()
    clean_subject = re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", str(subject or "")).strip()
    clean_msg = str(message or "").strip()
    clean_order = re.sub(r"[\r\n\x00-\x1f\x7f]+", "", str(order_id or "")).strip()[:80]
    if not clean_email or "@" not in clean_email or len(clean_email) > 254 or not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", clean_email):
        raise ValueError("Please enter a valid email address so we can reply.")
    if clean_cat not in SUPPORT_TICKET_CATEGORIES:
        raise ValueError("Unsupported support category.")
    if len(clean_subject) < 3 or len(clean_subject) > 140:
        raise ValueError("Subject must be between 3 and 140 characters.")
    if len(clean_msg) < 10 or len(clean_msg) > 2000:
        raise ValueError("Support description must contain 10 to 2000 characters.")
    ctx_json = "{}"
    if isinstance(page_context, dict):
        safe_ctx = {
            str(k)[:40]: re.sub(r"[\x00-\x1f\x7f]+", " ", str(v))[:160]
            for k, v in list(page_context.items())[:10]
        }
        ctx_json = json.dumps(safe_ctx, ensure_ascii=False)
    ticket_id = uuid.uuid4().hex
    ticket_ref = f"PP-{ticket_id[:6].upper()}"
    now = time.time()
    with closing(connect()) as connection:
        connection.execute(
            """INSERT INTO support_tickets (id, ticket_ref, user_id, email, category, subject, message, order_id, page_context, status, ip_address, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)""",
            (ticket_id, ticket_ref, user_id, clean_email, clean_cat, clean_subject, clean_msg, clean_order, ctx_json, str(ip_address or "")[:64], now, now),
        )
        connection.commit()
    return {
        "id": ticket_id,
        "ticket_ref": ticket_ref,
        "email": clean_email,
        "category": clean_cat,
        "subject": clean_subject,
        "status": "open",
        "created_at": now,
    }


def list_support_tickets_for_user(user_id: str, limit: int = 20) -> list[dict]:
    if not user_id:
        return []
    with closing(connect()) as connection:
        rows = connection.execute(
            """SELECT id, ticket_ref, category, subject, order_id, status, created_at, updated_at
               FROM support_tickets WHERE user_id = ? ORDER BY created_at DESC LIMIT ?""",
            (user_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def admin_get_support_tickets(limit: int = 200) -> list[dict]:
    with closing(connect()) as connection:
        rows = connection.execute(
            """SELECT id, ticket_ref, user_id, email, category, subject, message, order_id, page_context,
                      status, ip_address, created_at, updated_at, last_reply, replied_at, replied_by
               FROM support_tickets ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def admin_get_support_ticket(ticket_id: str) -> dict | None:
    with closing(connect()) as connection:
        row = connection.execute(
            """SELECT id, ticket_ref, user_id, email, category, subject, message, order_id, page_context,
                      status, ip_address, created_at, updated_at, last_reply, replied_at, replied_by
               FROM support_tickets WHERE id = ?""",
            (str(ticket_id or "").strip(),),
        ).fetchone()
    return dict(row) if row else None


def admin_reply_support_ticket(
    ticket_id: str,
    reply_message: str,
    actor_email: str,
    *,
    mark_resolved: bool = False,
) -> dict | None:
    clean_id = str(ticket_id or "").strip()
    clean_reply = str(reply_message or "").strip()
    if not clean_id or len(clean_reply) < 2:
        raise ValueError("Reply message must not be empty.")
    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT id, ticket_ref, email, subject, status FROM support_tickets WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if not existing:
            connection.rollback()
            return None
        new_status = "resolved" if mark_resolved else str(existing["status"] or "open")
        connection.execute(
            """UPDATE support_tickets
               SET last_reply = ?, replied_at = ?, replied_by = ?, status = ?, updated_at = ?
               WHERE id = ?""",
            (clean_reply[:4000], now, str(actor_email or "admin").strip(), new_status, now, clean_id),
        )
        connection.commit()
    return admin_get_support_ticket(clean_id)


def admin_update_support_ticket_status(ticket_id: str, status: str) -> bool:
    clean_status = str(status or "").strip().lower()
    if clean_status not in {"open", "resolved"}:
        raise ValueError("Ticket status must be open or resolved.")
    with closing(connect()) as connection:
        res = connection.execute(
            "UPDATE support_tickets SET status = ?, updated_at = ? WHERE id = ?",
            (clean_status, time.time(), ticket_id.strip()),
        )
        connection.commit()
        return res.rowcount > 0


def admin_delete_support_ticket(ticket_id: str) -> bool:
    with closing(connect()) as connection:
        res = connection.execute("DELETE FROM support_tickets WHERE id = ?", (ticket_id.strip(),))
        connection.commit()
        return res.rowcount > 0


def admin_get_revenue_analytics() -> dict:
    """Report deduplicated verified INR payments and a configurable fee estimate."""
    with closing(connect()) as connection:
        paid_users_rows = connection.execute(
            """SELECT id, email, tier, cashfree_order_id, subscription_status, created_at
               FROM users WHERE lower(tier) != 'free' AND lower(subscription_status) = 'active'
               ORDER BY created_at DESC"""
        ).fetchall()
        event_rows = connection.execute(
            """SELECT id, event_type, customer_id, payload, created_at FROM billing_events
               ORDER BY created_at DESC"""
        ).fetchall()
        user_rows = connection.execute(
            "SELECT id, email, tier, cashfree_order_id, payment_customer_id FROM users"
        ).fetchall()

    user_by_order = {str(row["cashfree_order_id"]): dict(row) for row in user_rows if row["cashfree_order_id"]}
    user_by_id = {str(row["id"]): dict(row) for row in user_rows}
    user_by_customer = {str(row["payment_customer_id"]): dict(row) for row in user_rows if row["payment_customer_id"]}
    order_sources: dict[str, str] = {}
    order_tiers: dict[str, str] = {}
    for event in event_rows:
        if event["event_type"] not in {"cashfree.order_created", "cashfree.demo_order_activated"}:
            continue
        try:
            created = json.loads(event["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(created, dict):
            order_sources[event["id"]] = str(created.get("gateway_environment") or "").upper()
            order_tiers[event["id"]] = created.get("tier")
    verified_orders: dict[str, dict] = {}
    accepted_types = {
        "cashfree.order_verified", "payment_success_webhook", "cashfree.payment_success_webhook",
        "cashfree.order_reconciled",
    }
    for event in event_rows:  # Query is newest first, so the latest verified event wins.
        event_type = str(event["event_type"] or "").strip().lower()
        if event_type not in accepted_types:
            continue
        try:
            payload = json.loads(event["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if event_type == "cashfree.order_reconciled" and str(payload.get("resolved_status") or "").upper() != "PAID":
            continue
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        order = data.get("order") if isinstance(data.get("order"), dict) else payload.get("order", {})
        payment = data.get("payment") if isinstance(data.get("payment"), dict) else payload.get("payment", {})
        if not isinstance(order, dict):
            order = {}
        if not isinstance(payment, dict):
            payment = {}
        status = str(
            payment.get("payment_status") or order.get("order_status")
            or payload.get("payment_status") or payload.get("order_status") or ""
        ).strip().lower()
        if payload.get("matches_checkout") is False or status not in {"paid", "success", "successful", "payment_success"}:
            continue

        order_id = str(
            order.get("order_id") or payment.get("order_id")
            or payload.get("order_id") or ""
        ).strip()
        if not order_id:
            continue
        amount_raw = (
            order.get("order_amount") or payment.get("payment_amount")
            or payload.get("order_amount") or payload.get("amount")
        )
        try:
            amount = Decimal(str(amount_raw))
        except (InvalidOperation, TypeError, ValueError):
            continue
        currency_raw = order.get("order_currency") or payload.get("currency")
        if not currency_raw:
            continue
        currency = str(currency_raw).upper()
        if not amount.is_finite() or amount <= 0 or currency != "INR":
            continue
        associated_user = user_by_order.get(order_id)
        customer_id = str(event["customer_id"] or "")
        associated_user = associated_user or user_by_id.get(customer_id) or user_by_customer.get(customer_id)
        associated_user_id = associated_user["id"] if associated_user else None
        source = order_sources.get(order_id) or str(payload.get("gateway_environment") or "").upper()
        source = source if source in {"PROD", "TEST", "SIMULATION"} else "UNKNOWN"
        verified_orders.setdefault(order_id, {
            "customer_id": customer_id or (associated_user["id"] if associated_user else None),
            "user_id": associated_user_id,
            "email": associated_user["email"] if associated_user else None,
            "tier": order_tiers.get(order_id) or (associated_user["tier"] if associated_user else None),
            "gateway_environment": source,
            "order_id": order_id,
            "amount": amount,
            "created_at": float(event["created_at"] or 0),
            "currency": "INR",
            # Keep verified sandbox/simulated events visibly distinct from
            # production receipts in the admin transaction table.
            "status": {
                "PROD": "Paid",
                "TEST": "Sandbox paid",
                "SIMULATION": "Simulated paid",
                "UNKNOWN": "Unclassified paid",
            }[source],
        })

    totals = {source: Decimal("0.00") for source in ("PROD", "TEST", "SIMULATION", "UNKNOWN")}
    for row in verified_orders.values():
        totals[row["gateway_environment"]] += row["amount"]
    gross = totals["PROD"]
    fee_percent = Decimal(str(PAYMENT_GATEWAY_FEE_PERCENT))
    gst_percent = Decimal(str(PAYMENT_GATEWAY_FEE_GST_PERCENT))
    fee_rate = (fee_percent / Decimal(100)) * (Decimal(1) + gst_percent / Decimal(100))
    estimated_fee = (gross * fee_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    estimated_net = gross - estimated_fee
    transactions = [
        {key: (float(value) if key == "amount" else value) for key, value in row.items() if key != "user_id"}
        for row in sorted(verified_orders.values(), key=lambda item: item["created_at"], reverse=True)[:20]
    ]
    verified_user_ids = {str(row["user_id"]) for row in verified_orders.values() if row["user_id"] and row["gateway_environment"] == "PROD"}
    paying_users = [dict(row) for row in paid_users_rows if str(row["id"]) in verified_user_ids]

    unknown_orders = admin_list_unknown_billing_orders(min_age_hours=0.0)
    unknown_over_24h = [o for o in unknown_orders if float(o.get("age_hours") or 0) >= 24.0]

    return {
        "paying_users_count": len(paying_users),
        "gross_revenue_inr": float(gross),
        "gateway_fee_percent": float(fee_percent),
        "gateway_fee_gst_percent": float(gst_percent),
        "gateway_fee_rate_percent": round(float(fee_rate * Decimal(100)), 4),
        "estimated_gateway_fees_inr": float(estimated_fee),
        "net_bank_payout_inr": float(estimated_net),
        "sandbox_gross_inr": float(totals["TEST"]),
        "unclassified_gross_inr": float(totals["UNKNOWN"]),
        "unknown_orders_count": len(unknown_orders),
        "unknown_orders_over_24h_count": len(unknown_over_24h),
        "revenue_basis": "Verified production INR orders only. Sandbox and unclassified history are shown separately. Estimates exclude refunds, disputes, and settlement adjustments.",
        "paying_users": paying_users,
        "recent_transactions": transactions,
    }


def _extract_order_id_from_event(event_id: str, payload: dict) -> str:
    order_obj = payload.get("order") or (payload.get("data") or {}).get("order") or {}
    if not isinstance(order_obj, dict):
        order_obj = {}
    payment_obj = payload.get("payment") or (payload.get("data") or {}).get("payment") or {}
    if not isinstance(payment_obj, dict):
        payment_obj = {}
    oid = (
        payload.get("order_id")
        or order_obj.get("order_id")
        or payment_obj.get("order_id")
    )
    if oid:
        return str(oid).strip()
    eid = str(event_id or "").strip()
    for suffix in (":verified", ":reconciled", ":refunded"):
        if eid.endswith(suffix):
            return eid[:-len(suffix)]
    if eid.startswith("order_"):
        return eid
    return ""


def _summarize_billing_orders(connection: sqlite3.Connection) -> dict[str, dict]:
    """Summarize each distinct Cashfree order_id with environment, status, owner, amount, and age."""
    now = time.time()
    rows = connection.execute(
        "SELECT id, event_type, customer_id, payload, created_at FROM billing_events ORDER BY created_at ASC"
    ).fetchall()
    orders: dict[str, dict] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        oid = _extract_order_id_from_event(row["id"], payload)
        if not oid:
            continue
        etype = str(row["event_type"] or "").strip().lower()
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        order_obj = data.get("order") if isinstance(data.get("order"), dict) else payload.get("order", {})
        if not isinstance(order_obj, dict):
            order_obj = {}
        entry = orders.setdefault(
            oid,
            {
                "order_id": oid,
                "event_ids": [],
                "user_id": row["customer_id"],
                "tier": "",
                "amount": None,
                "currency": "INR",
                "gateway_environment": "UNKNOWN",
                "status": "PENDING",
                "created_at": float(row["created_at"] or 0),
                "updated_at": float(row["created_at"] or 0),
            },
        )
        entry["event_ids"].append(str(row["id"]))
        entry["created_at"] = min(entry["created_at"], float(row["created_at"] or now))
        entry["updated_at"] = max(entry["updated_at"], float(row["created_at"] or 0))
        if payload.get("user_id"):
            entry["user_id"] = str(payload["user_id"])
        elif row["customer_id"] and not entry["user_id"]:
            entry["user_id"] = str(row["customer_id"])
        if payload.get("tier"):
            entry["tier"] = str(payload["tier"]).lower()
        amt = payload.get("amount") or payload.get("order_amount") or order_obj.get("order_amount")
        if amt is not None:
            entry["amount"] = amt
        env = str(payload.get("gateway_environment") or "").upper()
        if env in {"PROD", "TEST", "SIMULATION"}:
            entry["gateway_environment"] = env
        if etype in {"cashfree.order_refunded", "refund_status_webhook", "dispute_created_webhook", "chargeback_webhook", "chargeback_created_webhook"}:
            entry["status"] = "REFUNDED"
        elif etype == "cashfree.order_reconciled":
            res_st = str(payload.get("resolved_status") or "").upper()
            if res_st in {"PAID", "FAILED", "EXPIRED"}:
                entry["status"] = res_st
        elif etype in {"cashfree.order_verified", "cashfree.demo_order_activated", "payment_success_webhook", "cashfree.payment_success_webhook"}:
            if entry["status"] != "REFUNDED":
                entry["status"] = "PAID"
    for entry in orders.values():
        entry["age_hours"] = round(max(0.0, (now - float(entry["created_at"] or now)) / 3600.0), 2)
    return orders


def admin_list_unknown_billing_orders(min_age_hours: float = 0.0) -> list[dict]:
    """List Cashfree billing orders that are unclassified (UNKNOWN env or unresolved pending status)."""
    with closing(connect()) as connection:
        orders = _summarize_billing_orders(connection)
    results = []
    for entry in orders.values():
        is_unknown_env = entry["gateway_environment"] == "UNKNOWN"
        is_unresolved_pending = entry["status"] == "PENDING"
        if not (is_unknown_env or is_unresolved_pending):
            continue
        if float(entry["age_hours"]) < float(min_age_hours):
            continue
        results.append(entry)
    results.sort(key=lambda item: float(item["created_at"]))
    return results


def admin_record_reconciled_billing_order(
    order_id: str,
    *,
    resolved_status: str,
    cashfree_payload: dict,
    gateway_environment: str,
) -> bool:
    """Persist Cashfree API reconciliation state without mutating verified live PROD PAID orders."""
    clean_status = str(resolved_status or "").upper()
    if clean_status not in {"PAID", "FAILED", "EXPIRED"}:
        raise ValueError("Resolved status must be PAID, FAILED, or EXPIRED.")
    env = str(gateway_environment or "UNKNOWN").upper()
    if env not in {"PROD", "TEST", "SIMULATION", "UNKNOWN"}:
        env = "UNKNOWN"
    with closing(connect()) as connection:
        orders = _summarize_billing_orders(connection)
        existing = orders.get(order_id)
        if existing and existing["gateway_environment"] == "PROD" and existing["status"] == "PAID":
            return False
        user_id = existing["user_id"] if existing else None
        created_payload = get_billing_event_payload(order_id) or {}
        event_payload = {
            **cashfree_payload,
            "order_id": order_id,
            "user_id": created_payload.get("user_id") or user_id,
            "tier": created_payload.get("tier") or (existing["tier"] if existing else None),
            "amount": created_payload.get("amount") or cashfree_payload.get("order_amount") or (existing["amount"] if existing else None),
            "currency": created_payload.get("currency") or cashfree_payload.get("order_currency") or "INR",
            "gateway_environment": env if env != "UNKNOWN" else (existing["gateway_environment"] if existing else "PROD"),
            "resolved_status": clean_status,
            "reconciled_at": time.time(),
        }
        connection.execute(
            "INSERT OR REPLACE INTO billing_events (id, event_type, customer_id, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (f"{order_id}:reconciled", "cashfree.order_reconciled", user_id, json.dumps(event_payload), time.time()),
        )
        connection.commit()
    return True


def _is_launch_test_email(email: str) -> bool:
    clean = str(email or "").strip().lower()
    local_part, _, domain = clean.rpartition("@")
    if not clean or not domain:
        return False
    if domain == "test" or domain.endswith((".test", ".invalid")) or "mail.tab.bot" in domain or "paperplanetest" in domain:
        return True
    if "paperplanetest" in local_part or re.fullmatch(r"k5mmx3[a-z0-9._-]*", local_part):
        return True
    explicit_marker = re.compile(r"(?:^|[._+-])(?:test|probe)(?:[._+-]|\d|$)", re.IGNORECASE)
    return bool(explicit_marker.search(local_part))


def _is_launch_test_feedback(message: str, email: str, test_user_emails: set[str]) -> bool:
    clean_email = str(email or "").strip().lower()
    if clean_email and (clean_email in test_user_emails or _is_launch_test_email(clean_email)):
        return True
    msg = str(message or "").strip().lower()
    return any(tok in msg for tok in ("retest", "please ignore", "synthetic", "smoke test", "qa probe"))


def admin_preview_launch_reset(*, protected_emails: set[str] | None = None) -> dict:
    """Preview all test accounts, test feedback rows, TEST/SIMULATION orders, and unknown orders for owner sign-off (ID 564)."""
    protected = {e.strip().lower() for e in (protected_emails or set()) if e.strip()}
    with closing(connect()) as connection:
        orders = _summarize_billing_orders(connection)
        live_prod_paid_users = {
            str(o["user_id"])
            for o in orders.values()
            if o["gateway_environment"] == "PROD" and o["status"] == "PAID" and o.get("user_id")
        }
        user_rows = connection.execute(
            "SELECT id, email, tier, created_at FROM users ORDER BY created_at DESC"
        ).fetchall()
        feedback_rows = connection.execute(
            "SELECT id, user_id, email, category, message, created_at FROM user_feedbacks ORDER BY created_at DESC"
        ).fetchall()

    test_users = []
    test_user_emails: set[str] = set()
    for row in user_rows:
        uid = str(row["id"])
        email = str(row["email"] or "").strip()
        if email.lower() in protected or uid in live_prod_paid_users:
            continue
        if _is_launch_test_email(email):
            test_users.append({"id": uid, "email": email, "tier": row["tier"], "created_at": row["created_at"]})
            test_user_emails.add(email.lower())

    test_feedback = []
    for row in feedback_rows:
        if _is_launch_test_feedback(row["message"], row["email"] or "", test_user_emails):
            test_feedback.append({
                "id": str(row["id"]),
                "email": row["email"] or "",
                "category": row["category"] or "general",
                "message": str(row["message"] or "")[:160],
                "created_at": row["created_at"],
            })

    test_orders = []
    preserved_prod_paid_count = 0
    for oid, o in orders.items():
        if o["gateway_environment"] == "PROD" and o["status"] == "PAID":
            preserved_prod_paid_count += 1
            continue
        if o["gateway_environment"] in {"TEST", "SIMULATION"}:
            test_orders.append({
                "order_id": oid,
                "gateway_environment": o["gateway_environment"],
                "status": o["status"],
                "tier": o["tier"],
                "amount": float(o["amount"]) if o["amount"] is not None else None,
                "created_at": o["created_at"],
            })

    unknown_orders = admin_list_unknown_billing_orders(min_age_hours=0.0)
    return {
        "test_users": test_users,
        "test_feedback": test_feedback,
        "test_orders": test_orders,
        "unknown_orders": unknown_orders,
        "summary": {
            "test_users_count": len(test_users),
            "test_feedback_count": len(test_feedback),
            "test_orders_count": len(test_orders),
            "unknown_orders_count": len(unknown_orders),
            "preserved_prod_paid_count": preserved_prod_paid_count,
        },
    }


def admin_execute_launch_reset(
    *,
    user_ids: list[str],
    feedback_ids: list[str],
    test_order_ids: list[str],
    protected_emails: set[str] | None = None,
) -> dict:
    """Delete only owner-reviewed test users, test feedback rows, and TEST/SIMULATION orders; never touch live PROD PAID orders."""
    preview = admin_preview_launch_reset(protected_emails=protected_emails)
    eligible_users = {item["id"]: item["email"] for item in preview["test_users"]}
    eligible_feedback = {item["id"] for item in preview["test_feedback"]}
    eligible_orders = {item["order_id"]: item for item in preview["test_orders"]}

    req_users = [str(u).strip() for u in user_ids if str(u).strip()]
    req_fb = [str(f).strip() for f in feedback_ids if str(f).strip()]
    req_orders = [str(o).strip() for o in test_order_ids if str(o).strip()]

    if any(u not in eligible_users for u in req_users) or any(f not in eligible_feedback for f in req_fb) or any(o not in eligible_orders for o in req_orders):
        raise ValueError("Reset selection changed or contains ineligible/live PAID items. Refresh the preview and retry.")

    deleted_jobs: list[str] = []
    deleted_orders_count = 0
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        orders_map = _summarize_billing_orders(connection)
        for uid in req_users:
            u_row = connection.execute("SELECT id, email, payment_customer_id FROM users WHERE id = ?", (uid,)).fetchone()
            if u_row:
                deleted_jobs.extend(_delete_user_rows(connection, str(u_row["id"]), str(u_row["email"]), u_row["payment_customer_id"]))
        for fid in req_fb:
            connection.execute("DELETE FROM user_feedbacks WHERE id = ?", (fid,))
        for oid in req_orders:
            o_entry = orders_map.get(oid)
            if not o_entry or (o_entry["gateway_environment"] == "PROD" and o_entry["status"] == "PAID"):
                connection.rollback()
                raise ValueError(f"Refusing to remove live production paid order {oid}.")
            for eid in o_entry["event_ids"]:
                connection.execute("DELETE FROM billing_events WHERE id = ?", (eid,))
            connection.execute("UPDATE users SET cashfree_order_id = NULL WHERE cashfree_order_id = ?", (oid,))
            deleted_orders_count += 1
        connection.commit()

    return {
        "deleted_users_count": len(req_users),
        "deleted_feedback_count": len(req_fb),
        "deleted_test_orders_count": deleted_orders_count,
        "preserved_prod_paid_count": preview["summary"]["preserved_prod_paid_count"],
        "job_ids": deleted_jobs,
    }


AI_PROVIDER_DEFAULTS = {
    "openai_compatible": "https://api.openai.com/v1",
    "bluesminds": BLUESMINDS_BASE_URL or "https://api.bluesminds.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "deepseek": "https://api.deepseek.com/v1",
    "nvidia": NVIDIA_BASE_URL or "https://integrate.api.nvidia.com/v1",
}
AI_PROVIDER_DEFAULT_MODELS = {
    "bluesminds": BLUESMINDS_MODEL or "openai/gpt-oss-20b",
    "nvidia": NVIDIA_PRIMARY_MODEL or "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "gemini": GEMINI_MODEL or "gemini-1.5-flash",
    "openai_compatible": os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
    "openrouter": os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini").strip() or "openai/gpt-4o-mini",
    "deepseek": os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat",
    "anthropic": os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest").strip() or "claude-3-5-sonnet-latest",
}


def default_model_for_provider(provider: str) -> str:
    clean = str(provider or "").strip().lower()
    return AI_PROVIDER_DEFAULT_MODELS.get(clean, BLUESMINDS_MODEL or "openai/gpt-oss-20b")


def env_ai_fallback_config(primary_provider: str = "", primary_model: str = "") -> dict[str, str]:
    """Build an environment-configured fallback target when no explicit DB fallback is set."""
    clean_primary = str(primary_provider or "").strip().lower()
    clean_model = str(primary_model or "").strip()
    if clean_primary == "nvidia":
        nvidia_key = _environment_ai_key("nvidia")
        if nvidia_key and NVIDIA_FALLBACK_MODEL and NVIDIA_FALLBACK_MODEL != clean_model:
            return {
                "provider": "nvidia",
                "model": NVIDIA_FALLBACK_MODEL,
                "base_url": AI_PROVIDER_DEFAULTS["nvidia"],
                "api_key": nvidia_key,
            }
    for candidate in ("nvidia", "bluesminds", "gemini", "openai_compatible"):
        if candidate == clean_primary:
            continue
        candidate_key = _environment_ai_key(candidate)
        if candidate_key:
            model = NVIDIA_FALLBACK_MODEL if candidate == "nvidia" else default_model_for_provider(candidate)
            if model:
                return {
                    "provider": candidate,
                    "model": model,
                    "base_url": AI_PROVIDER_DEFAULTS[candidate],
                    "api_key": candidate_key,
                }
    return {}
AI_PROVIDER_HOSTS = {
    "bluesminds": {"api.bluesminds.com"},
    "openrouter": {"openrouter.ai", "www.openrouter.ai"},
    "anthropic": {"api.anthropic.com"},
    "gemini": {"generativelanguage.googleapis.com"},
    "deepseek": {"api.deepseek.com"},
    "nvidia": {"integrate.api.nvidia.com"},
}


def _validate_ai_base_url(provider: str, base_url: str) -> str:
    if provider not in AI_PROVIDER_DEFAULTS:
        raise ValueError("Unsupported AI provider.")
    if len(base_url) > 2048:
        raise ValueError("AI base URL is too long.")
    parsed = urlsplit(base_url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("AI endpoint must be an HTTPS URL without embedded credentials.")
    if parsed.query or parsed.fragment or parsed.port not in (None, 443):
        raise ValueError("AI endpoint cannot include a query, fragment, or nonstandard port.")
    host = parsed.hostname.rstrip(".").lower()
    expected_hosts = AI_PROVIDER_HOSTS.get(provider)
    if expected_hosts and host not in expected_hosts:
        raise ValueError("This provider must use its official HTTPS API host.")
    if not expected_hosts:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address and (not address.is_global or address.is_multicast or address.is_unspecified):
            raise ValueError("AI endpoint cannot target a private or reserved IP address.")
        if not address:
            try:
                resolved = {
                    ipaddress.ip_address(item[4][0].split("%", 1)[0])
                    for item in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
                }
            except (OSError, ValueError) as error:
                raise ValueError("AI endpoint host did not resolve to a public address.") from error
            if not resolved or any(not address.is_global or address.is_multicast or address.is_unspecified for address in resolved):
                raise ValueError("AI endpoint cannot resolve to a private or reserved address.")
    return base_url.strip().rstrip("/")


def _ai_settings_fernet():
    from cryptography.fernet import Fernet, InvalidToken

    key = (os.getenv("PAPERPLANE_AI_SETTINGS_ENCRYPTION_KEY", "").strip() or AI_SETTINGS_ENCRYPTION_KEY)
    if not key:
        raise RuntimeError("PAPERPLANE_AI_SETTINGS_ENCRYPTION_KEY is required to store AI credentials.")
    try:
        return Fernet(key.encode("ascii")), InvalidToken
    except (ValueError, UnicodeEncodeError) as error:
        raise RuntimeError("PAPERPLANE_AI_SETTINGS_ENCRYPTION_KEY is invalid.") from error


def _default_ai_provider() -> str:
    if BLUESMINDS_API_KEY:
        return "bluesminds"
    if NVIDIA_API_KEY:
        return "nvidia"
    if GEMINI_API_KEY:
        return "gemini"
    if OPENAI_API_KEY:
        return "openai_compatible"
    return AI_PROVIDER if AI_PROVIDER in AI_PROVIDER_DEFAULTS else "bluesminds"


def _environment_ai_key(provider: str) -> str:
    if provider == "nvidia":
        return NVIDIA_API_KEY or os.getenv("NVIDIA_API_KEY", "").strip()
    if provider == "gemini":
        return GEMINI_API_KEY or os.getenv("GEMINI_API_KEY", "").strip()
    if provider == "bluesminds":
        return BLUESMINDS_API_KEY or os.getenv("BLUESMINDS_API_KEY", "").strip()
    if provider == "openai_compatible":
        return OPENAI_API_KEY or os.getenv("OPENAI_API_KEY", "").strip()
    return ""


def _ai_provider_key_setting(provider: str) -> str:
    return f"AI_API_KEY__{provider}"


def _read_ai_settings(connection: sqlite3.Connection) -> tuple[dict[str, str], str, bool]:
    settings = dict(connection.execute("SELECT key, value FROM admin_system_settings").fetchall())
    provider = settings.get("AI_PROVIDER") or _default_ai_provider()
    provider_key_name = _ai_provider_key_setting(provider)
    stored_key = settings.get(provider_key_name, "")
    source_key_name = provider_key_name
    legacy_key = settings.get("AI_API_KEY", "")
    legacy_provider = settings.get("AI_API_KEY_PROVIDER") or provider
    if not stored_key and legacy_key and legacy_provider == provider:
        stored_key = legacy_key
        source_key_name = "AI_API_KEY"
    needs_encryption = bool(stored_key and not stored_key.startswith("fernet:v1:"))
    if stored_key.startswith("fernet:v1:"):
        fernet, invalid_token = _ai_settings_fernet()
        try:
            raw_key = fernet.decrypt(stored_key.removeprefix("fernet:v1:").encode("ascii")).decode("utf-8")
        except (invalid_token, UnicodeDecodeError) as error:
            raise RuntimeError("Saved AI credentials cannot be decrypted with the configured encryption key.") from error
        if source_key_name == "AI_API_KEY":
            connection.execute(
                "INSERT INTO admin_system_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (provider_key_name, stored_key, time.time()),
            )
            connection.execute("DELETE FROM admin_system_settings WHERE key IN ('AI_API_KEY', 'AI_API_KEY_PROVIDER')")
            connection.commit()
        if legacy_key and source_key_name != "AI_API_KEY":
            connection.execute("DELETE FROM admin_system_settings WHERE key IN ('AI_API_KEY', 'AI_API_KEY_PROVIDER')")
            connection.commit()
        return settings, raw_key, False
    if needs_encryption:
        try:
            fernet, _ = _ai_settings_fernet()
        except RuntimeError:
            return settings, "", True
        encrypted = "fernet:v1:" + fernet.encrypt(stored_key.encode("utf-8")).decode("ascii")
        connection.execute(
            "INSERT INTO admin_system_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (provider_key_name, encrypted, time.time()),
        )
        if source_key_name == "AI_API_KEY":
            connection.execute("DELETE FROM admin_system_settings WHERE key IN ('AI_API_KEY', 'AI_API_KEY_PROVIDER')")
        connection.commit()
        return settings, stored_key, False
    if legacy_key and source_key_name != "AI_API_KEY":
        # A provider-specific key already exists; remove any unused legacy copy.
        connection.execute("DELETE FROM admin_system_settings WHERE key IN ('AI_API_KEY', 'AI_API_KEY_PROVIDER')")
        connection.commit()
    return settings, "", False


def _read_ai_fallback_settings(connection: sqlite3.Connection) -> tuple[dict[str, str], bool]:
    row = connection.execute(
        "SELECT value FROM admin_system_settings WHERE key = 'AI_FALLBACK_CONFIG'"
    ).fetchone()
    if not row:
        return {}, False
    value = str(row[0] or "")
    if not value.startswith("fernet:v1:"):
        return {}, bool(value)
    fernet, invalid_token = _ai_settings_fernet()
    try:
        payload = json.loads(fernet.decrypt(value.removeprefix("fernet:v1:").encode("ascii")).decode("utf-8"))
    except (invalid_token, UnicodeDecodeError, json.JSONDecodeError, TypeError) as error:
        raise RuntimeError("Saved fallback AI credentials cannot be decrypted with the configured encryption key.") from error
    if not isinstance(payload, dict):
        raise RuntimeError("Saved fallback AI configuration is invalid.")
    provider = str(payload.get("provider") or "").strip().lower()
    if provider not in AI_PROVIDER_DEFAULTS:
        raise RuntimeError("Saved fallback AI provider is unsupported.")
    model = str(payload.get("model") or "").strip()
    api_key = str(payload.get("api_key") or "").strip()
    base_url = _validate_ai_base_url(provider, str(payload.get("base_url") or AI_PROVIDER_DEFAULTS[provider]))
    if not model or not api_key:
        raise RuntimeError("Saved fallback AI configuration is incomplete.")
    return {"provider": provider, "model": model, "base_url": base_url, "api_key": api_key}, False


def admin_get_ai_config() -> dict:
    """Return runtime selection with the credential masked; never return stored plaintext."""
    try:
        with closing(connect()) as connection:
            settings, saved_key, needs_encryption = _read_ai_settings(connection)
            fallback, fallback_needs_encryption = _read_ai_fallback_settings(connection)
    except RuntimeError:
        with closing(connect()) as connection:
            settings = dict(connection.execute(
                "SELECT key, value FROM admin_system_settings WHERE key != 'AI_API_KEY' AND key != 'AI_API_KEY_PROVIDER' AND key NOT LIKE 'AI_API_KEY__%'"
            ).fetchall())
        saved_key, needs_encryption = "", True
        fallback, fallback_needs_encryption = {}, True
    provider = settings.get("AI_PROVIDER") or _default_ai_provider()
    model = settings.get("AI_MODEL") or default_model_for_provider(provider)
    base_url = settings.get("AI_BASE_URL") or AI_PROVIDER_DEFAULTS.get(provider, AI_PROVIDER_DEFAULTS["bluesminds"])
    raw_key = saved_key or _environment_ai_key(provider)
    if not fallback:
        fallback = env_ai_fallback_config(provider, model)
    masked_key = f"{raw_key[:4]}••••••••{raw_key[-4:]}" if len(raw_key) > 8 else ("••••••••" if raw_key else "")
    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key_masked": masked_key,
        "has_key": bool(raw_key),
        "key_needs_encryption": needs_encryption,
        "fallback_provider": fallback.get("provider", ""),
        "fallback_model": fallback.get("model", ""),
        "fallback_base_url": fallback.get("base_url", ""),
        "fallback_api_key_masked": (
            f"{fallback['api_key'][:4]}••••••••{fallback['api_key'][-4:]}"
            if len(fallback.get("api_key", "")) > 8 else ("••••••••" if fallback.get("api_key") else "")
        ),
        "fallback_has_key": bool(fallback.get("api_key")),
        "fallback_key_needs_encryption": fallback_needs_encryption,
    }


def admin_set_ai_config(
    provider: str,
    model: str,
    base_url: str,
    api_key: str | None = None,
    fallback_provider: str | None = None,
    fallback_model: str | None = None,
    fallback_base_url: str | None = None,
    fallback_api_key: str | None = None,
) -> dict:
    """Validate the provider endpoint and encrypt any newly supplied API key at rest."""
    clean_provider = (provider or "").strip().lower()
    if clean_provider not in AI_PROVIDER_DEFAULTS:
        raise ValueError("Unsupported AI provider.")
    clean_model = (model or "").strip()
    if not clean_model or len(clean_model) > 200 or any(ord(ch) < 32 for ch in clean_model):
        raise ValueError("Enter a valid AI model identifier (1–200 characters).")
    clean_base_url = _validate_ai_base_url(clean_provider, (base_url or AI_PROVIDER_DEFAULTS[clean_provider]).strip())
    clean_key = (api_key or "").strip()
    encrypted_key = None
    if clean_key and "••" not in clean_key:
        if len(clean_key) > 4096:
            raise ValueError("AI API key is too long.")
        fernet, _ = _ai_settings_fernet()
        encrypted_key = "fernet:v1:" + fernet.encrypt(clean_key.encode("utf-8")).decode("ascii")

    fallback_payload: dict[str, str] | None = None
    disable_fallback = fallback_provider is not None and not fallback_provider.strip()
    if fallback_provider is not None and not disable_fallback:
        clean_fallback_provider = fallback_provider.strip().lower()
        if clean_fallback_provider not in AI_PROVIDER_DEFAULTS:
            raise ValueError("Unsupported fallback AI provider.")
        clean_fallback_model = (fallback_model or "").strip()
        if not clean_fallback_model or len(clean_fallback_model) > 200 or any(ord(ch) < 32 for ch in clean_fallback_model):
            raise ValueError("Enter a valid fallback AI model identifier (1–200 characters).")
        clean_fallback_base = _validate_ai_base_url(
            clean_fallback_provider,
            (fallback_base_url or AI_PROVIDER_DEFAULTS[clean_fallback_provider]).strip(),
        )
        clean_fallback_key = (fallback_api_key or "").strip()
        if "••" in clean_fallback_key:
            clean_fallback_key = ""
        if clean_fallback_key and len(clean_fallback_key) > 4096:
            raise ValueError("Fallback AI API key is too long.")
        fallback_payload = {
            "provider": clean_fallback_provider,
            "model": clean_fallback_model,
            "base_url": clean_fallback_base,
            "api_key": clean_fallback_key,
        }

    now = time.time()
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        settings, _, needs_encryption = _read_ai_settings(connection)
        current_provider = settings.get("AI_PROVIDER") or _default_ai_provider()
        if needs_encryption and current_provider != clean_provider and not encrypted_key:
            raise RuntimeError(
                "Configure the AI settings encryption key and re-enter the current provider key before switching providers."
            )
        if fallback_provider is not None and not disable_fallback:
            current_fallback, fallback_needs_encryption = _read_ai_fallback_settings(connection)
            if fallback_needs_encryption:
                raise RuntimeError("The saved fallback key must be re-entered before it can be changed or used.")
            if fallback_payload is not None and not fallback_payload["api_key"]:
                if current_fallback.get("provider") != fallback_payload["provider"]:
                    raise ValueError("Enter an API key when changing the fallback provider.")
                fallback_payload["api_key"] = current_fallback.get("api_key", "")
            if fallback_payload is not None and not fallback_payload["api_key"]:
                raise ValueError("Enter a fallback provider API key.")
        for key, value in (
            ("AI_PROVIDER", clean_provider),
            ("AI_MODEL", clean_model),
            ("AI_BASE_URL", clean_base_url),
        ):
            connection.execute(
                "INSERT INTO admin_system_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, now),
            )
        if encrypted_key:
            connection.execute(
                "INSERT INTO admin_system_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (_ai_provider_key_setting(clean_provider), encrypted_key, now),
            )
        if disable_fallback:
            connection.execute("DELETE FROM admin_system_settings WHERE key = 'AI_FALLBACK_CONFIG'")
        elif fallback_payload is not None:
            fernet, _ = _ai_settings_fernet()
            encrypted_fallback = "fernet:v1:" + fernet.encrypt(
                json.dumps(fallback_payload, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
            connection.execute(
                "INSERT INTO admin_system_settings (key, value, updated_at) VALUES ('AI_FALLBACK_CONFIG', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (encrypted_fallback, now),
            )
        connection.commit()
    return admin_get_ai_config()


def get_runtime_ai_credentials() -> dict:
    """Read the selected AI provider and decrypt its key only for server-side inference."""
    try:
        with closing(connect()) as connection:
            settings, saved_key, needs_encryption = _read_ai_settings(connection)
            fallback, _ = _read_ai_fallback_settings(connection)
    except sqlite3.Error:
        settings, saved_key, needs_encryption = {}, "", False
        fallback = {}
    if needs_encryption:
        raise RuntimeError("Stored AI credentials are plaintext; configure encryption and save the key again.")
    provider = settings.get("AI_PROVIDER") or _default_ai_provider()
    if provider not in AI_PROVIDER_DEFAULTS:
        raise RuntimeError("The configured AI provider is not supported.")
    model = settings.get("AI_MODEL") or (
        GEMINI_MODEL if provider == "gemini"
        else BLUESMINDS_MODEL if provider == "bluesminds"
        else NVIDIA_PRIMARY_MODEL if provider == "nvidia"
        else ""
    )
    base_url = settings.get("AI_BASE_URL") or AI_PROVIDER_DEFAULTS[provider]
    base_url = _validate_ai_base_url(provider, base_url)
    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key": saved_key or _environment_ai_key(provider),
        "fallback": fallback,
    }


_AI_PROVIDER_HEALTH_STATUSES = {"not_checked", "available", "rate_limited", "unavailable", "invalid_response"}
_AI_PROVIDER_HEALTH_FAILURES = {None, "rate_limit", "network", "invalid_response", "provider_error"}
_AI_PROVIDER_HEALTH_PROVIDERS = {"bluesminds", "openai_compatible", "openrouter", "anthropic", "gemini", "deepseek", "nvidia", "unavailable"}


def set_ai_provider_health_status(status: dict) -> None:
    """Persist only sanitized provider health metadata shared across app workers."""
    if not isinstance(status, dict):
        return
    last_status = status.get("last_status")
    last_provider = status.get("last_provider")
    last_failure = status.get("last_failure")
    clean = {
        "last_request_at": status.get("last_request_at") if isinstance(status.get("last_request_at"), str) else None,
        "last_status": last_status if isinstance(last_status, str) and last_status in _AI_PROVIDER_HEALTH_STATUSES else "unavailable",
        "last_provider": last_provider if isinstance(last_provider, str) and last_provider in _AI_PROVIDER_HEALTH_PROVIDERS else "unavailable",
        "fallback_active": bool(status.get("fallback_active")),
        "last_failure": last_failure if last_failure is None or (isinstance(last_failure, str) and last_failure in _AI_PROVIDER_HEALTH_FAILURES) else None,
    }
    encoded = json.dumps(clean, separators=(",", ":"))
    with closing(connect()) as connection:
        connection.execute(
            "INSERT INTO admin_system_settings (key, value, updated_at) VALUES ('AI_PROVIDER_HEALTH', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (encoded, time.time()),
        )
        connection.commit()


def get_ai_provider_health_status() -> dict:
    """Read shared sanitized provider health metadata; return empty on first run."""
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT value FROM admin_system_settings WHERE key='AI_PROVIDER_HEALTH'"
        ).fetchone()
    if not row:
        return {}
    try:
        saved = json.loads(row["value"])
    except (TypeError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    last_status = saved.get("last_status")
    last_provider = saved.get("last_provider")
    last_failure = saved.get("last_failure")
    return {
        "last_request_at": saved.get("last_request_at") if isinstance(saved.get("last_request_at"), str) else None,
        "last_status": last_status if isinstance(last_status, str) and last_status in _AI_PROVIDER_HEALTH_STATUSES else "unavailable",
        "last_provider": last_provider if isinstance(last_provider, str) and last_provider in _AI_PROVIDER_HEALTH_PROVIDERS else "unavailable",
        "fallback_active": bool(saved.get("fallback_active")),
        "last_failure": last_failure if last_failure is None or (isinstance(last_failure, str) and last_failure in _AI_PROVIDER_HEALTH_FAILURES) else None,
    }
