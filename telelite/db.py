import hashlib
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import config
from .utils import is_allowed_user

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    telegram_user_id INTEGER NOT NULL,
    phone_number TEXT NOT NULL,
    encrypted_session TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_active_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- Hashes of tokens whose session timed out, kept for a while so a client
-- can be told "your login expired" rather than "this token was never
-- valid" (e.g. a phone token unlocked with the wrong PIN).
CREATE TABLE IF NOT EXISTS ended_sessions (
    token_hash TEXT PRIMARY KEY,
    ended_at TEXT NOT NULL
);

-- One row per request that presented a token that was never issued (a
-- guess, or a phone token unlocked with the wrong PIN). Too many of them
-- stops token checks for a while: see lookup_session.
CREATE TABLE IF NOT EXISTS auth_failures (
    ip TEXT NOT NULL,
    failed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_failures_at ON auth_failures (failed_at);

CREATE TABLE IF NOT EXISTS pending_logins (
    pending_id TEXT PRIMARY KEY,
    phone_number TEXT NOT NULL,
    phone_code_hash TEXT NOT NULL,
    encrypted_session TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


# How long a timed-out token is still recognised as "expired".
ENDED_SESSION_MEMORY_DAYS = 30


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _remember_ended(conn, tokens):
    now_iso = _iso(_now())
    for token in tokens:
        conn.execute(
            "INSERT OR REPLACE INTO ended_sessions (token_hash, ended_at) VALUES (?, ?)",
            (_token_hash(token), now_iso),
        )


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _parse(iso_str):
    return datetime.fromisoformat(iso_str)


@contextmanager
def _connect():
    if config.TURSO_DATABASE_URL:
        import libsql

        conn = libsql.connect(config.TURSO_DATABASE_URL, auth_token=config.TURSO_AUTH_TOKEN)
    else:
        os.makedirs(os.path.dirname(config.DATABASE_PATH) or ".", exist_ok=True)
        conn = sqlite3.connect(config.DATABASE_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _fetchone(conn, sql, params):
    """Returns the first row as a dict, or None. Built from cursor.description
    because libsql connections don't support sqlite3's row_factory."""
    cursor = conn.execute(sql, params)
    row = cursor.fetchone()
    if row is None:
        return None
    return {col[0]: value for col, value in zip(cursor.description, row)}


def init_db():
    with _connect() as conn:
        conn.executescript(SCHEMA)


def create_pending_login(pending_id, phone_number, phone_code_hash, encrypted_session):
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending_logins "
            "(pending_id, phone_number, phone_code_hash, encrypted_session, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (pending_id, phone_number, phone_code_hash, encrypted_session, _iso(_now())),
        )


def get_pending_login(pending_id):
    with _connect() as conn:
        row = _fetchone(
            conn, "SELECT * FROM pending_logins WHERE pending_id = ?", (pending_id,)
        )
    if row is None:
        return None
    created_at = _parse(row["created_at"])
    if _now() - created_at > timedelta(minutes=config.PENDING_LOGIN_TTL_MINUTES):
        delete_pending_login(pending_id)
        return None
    return row


def delete_pending_login(pending_id):
    with _connect() as conn:
        conn.execute("DELETE FROM pending_logins WHERE pending_id = ?", (pending_id,))


def create_session(token, telegram_user_id, phone_number, encrypted_session):
    now = _now()
    expires_at = now + timedelta(hours=config.SESSION_TTL_HOURS)
    with _connect() as conn:
        conn.execute(
            "INSERT INTO sessions "
            "(token, telegram_user_id, phone_number, encrypted_session, "
            " created_at, last_active_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                token,
                telegram_user_id,
                phone_number,
                encrypted_session,
                _iso(now),
                _iso(now),
                _iso(expires_at),
            ),
        )


def _session_in(conn, token):
    row = _fetchone(conn, "SELECT * FROM sessions WHERE token = ?", (token,))
    if row is None:
        return None
    if _now() > _parse(row["expires_at"]) or not is_allowed_user(row["telegram_user_id"]):
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        _remember_ended(conn, [token])
        return None
    now = _now()
    new_expiry = now + timedelta(hours=config.SESSION_TTL_HOURS)
    conn.execute(
        "UPDATE sessions SET last_active_at = ?, expires_at = ? WHERE token = ?",
        (_iso(now), _iso(new_expiry), token),
    )
    return row


def get_session(token):
    """Returns the session row and slides its expiry forward, or None if
    missing/expired/no longer allowed (such rows are deleted)."""
    with _connect() as conn:
        return _session_in(conn, token)


def _ended_in(conn, token):
    row = _fetchone(
        conn, "SELECT 1 AS found FROM ended_sessions WHERE token_hash = ?", (_token_hash(token),)
    )
    return row is not None


def session_ended(token):
    """True if this token belonged to a session that has since timed out
    (within the last ENDED_SESSION_MEMORY_DAYS), as opposed to a token that
    was never issued."""
    with _connect() as conn:
        return _ended_in(conn, token)


def _wait_out(times, limit, window, now):
    """Seconds until fewer than `limit` of `times` (sorted) fall inside
    `window`, or 0 if that's already so."""
    recent = [t for t in times if now - t < window]
    if len(recent) < limit:
        return 0
    unlock = recent[len(recent) - limit] + window
    return max(1, math.ceil((unlock - now).total_seconds()))


def _lockout_in(conn, ip):
    now = _now()
    ip_window = timedelta(minutes=config.AUTH_FAIL_IP_WINDOW_MINUTES)
    all_window = timedelta(minutes=config.AUTH_FAIL_GLOBAL_WINDOW_MINUTES)
    rows = conn.execute(
        "SELECT ip, failed_at FROM auth_failures WHERE failed_at >= ? ORDER BY failed_at",
        (_iso(now - max(ip_window, all_window)),),
    ).fetchall()
    failures = [(r[0], _parse(r[1])) for r in rows]
    return max(
        _wait_out([t for i, t in failures if i == ip], config.AUTH_FAIL_IP_LIMIT, ip_window, now),
        _wait_out([t for _, t in failures], config.AUTH_FAIL_GLOBAL_LIMIT, all_window, now),
    )


def lookup_session(token, ip):
    """Checks a presented token, throttling guesses. Returns
    (row, problem, retry_after): row is the session (expiry slid forward)
    or None; problem is None, "session_expired", "not_authenticated" or
    "too_many_attempts"; retry_after is seconds, for the last one.

    A token that was never issued counts as a failure for `ip`. Too many
    from one address, or from everyone together (a guesser can change
    address), stops all token checks until the oldest age out. Checks stop
    even for good tokens: answering them would tell a guesser which guess
    was right, e.g. when brute-forcing a phone's PIN-locked token."""
    with _connect() as conn:
        wait = _lockout_in(conn, ip)
        if wait:
            return None, "too_many_attempts", wait
        row = _session_in(conn, token)
        if row is not None:
            return row, None, 0
        if _ended_in(conn, token):
            return None, "session_expired", 0
        conn.execute(
            "INSERT INTO auth_failures (ip, failed_at) VALUES (?, ?)", (ip, _iso(_now()))
        )
        return None, "not_authenticated", 0


def delete_session(token):
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def purge_expired():
    now_iso = _iso(_now())
    with _connect() as conn:
        cursor = conn.execute("SELECT token FROM sessions WHERE expires_at < ?", (now_iso,))
        _remember_ended(conn, [r[0] for r in cursor.fetchall()])
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso,))
        forget = _iso(_now() - timedelta(days=ENDED_SESSION_MEMORY_DAYS))
        conn.execute("DELETE FROM ended_sessions WHERE ended_at < ?", (forget,))
        cutoff = _iso(_now() - timedelta(minutes=config.PENDING_LOGIN_TTL_MINUTES))
        conn.execute("DELETE FROM pending_logins WHERE created_at < ?", (cutoff,))
        window = max(config.AUTH_FAIL_IP_WINDOW_MINUTES, config.AUTH_FAIL_GLOBAL_WINDOW_MINUTES)
        stale = _iso(_now() - timedelta(minutes=window))
        conn.execute("DELETE FROM auth_failures WHERE failed_at < ?", (stale,))
