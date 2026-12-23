import atexit
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import settings  # noqa: F401  (loads .env)

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing. Set it in .env locally or in Fly secrets.")

# Statuses in which a person may still change, approve or reject a ticket.
OPEN_STATUSES = ("received", "pending_approval", "ai_failed", "send_failed")

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS tickets (
        id                SERIAL PRIMARY KEY,
        message_id        TEXT UNIQUE,
        from_email        TEXT NOT NULL,
        from_name         TEXT,
        to_email          TEXT,
        subject           TEXT,
        body              TEXT,
        store_id          TEXT DEFAULT 'healtence',
        route_method      TEXT DEFAULT 'alias',
        route_confidence  REAL DEFAULT 1.0,
        intent            TEXT,
        order_id          TEXT,
        language          TEXT,
        ai_summary        TEXT,
        ai_confidence     REAL,
        order_verified    INTEGER DEFAULT 0,
        draft_subject     TEXT,
        draft_body        TEXT,
        status            TEXT NOT NULL DEFAULT 'received',
        error_detail      TEXT,
        retry_count       INTEGER DEFAULT 0,
        reviewer_note     TEXT,
        created_at        TEXT NOT NULL,
        updated_at        TEXT,
        reviewed_at       TEXT,
        sent_at           TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ticket_events (
        id          SERIAL PRIMARY KEY,
        ticket_id   INTEGER NOT NULL,
        event_type  TEXT NOT NULL,
        detail      TEXT,
        actor       TEXT,
        created_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id             SERIAL PRIMARY KEY,
        username       TEXT NOT NULL UNIQUE,
        password_hash  TEXT NOT NULL,
        role           TEXT NOT NULL DEFAULT 'viewer'
                       CHECK (role IN ('admin', 'reviewer', 'viewer')),
        is_active      INTEGER NOT NULL DEFAULT 1,
        created_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token       TEXT PRIMARY KEY,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        username    TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        user_agent  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS login_attempts (
        id          BIGSERIAL PRIMARY KEY,
        username    TEXT NOT NULL,
        ip          TEXT NOT NULL,
        created_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS known_devices (
        token       TEXT PRIMARY KEY,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at  TEXT NOT NULL
    )
    """,
    # Upgrades for databases made by earlier versions. All are safe to repeat.
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS attachments TEXT",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS warnings TEXT",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS draft_warnings TEXT",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS deleted_at TEXT",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS email_date TEXT",
    # A person asked for a reply, so the AI must not sort the email as automatic again.
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS reply_wanted BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_last_step BIGINT",
    # The audit trail must outlive a deleted ticket.
    "ALTER TABLE ticket_events DROP CONSTRAINT IF EXISTS ticket_events_ticket_id_fkey",
    # Earlier versions left the customer's address in the history of deleted tickets.
    "UPDATE ticket_events SET detail = '' WHERE detail <> '' AND ticket_id IN "
    "(SELECT id FROM tickets WHERE deleted_at IS NOT NULL)",
    # Session tokens are stored as 64-character hashes. Older rows hold usable tokens.
    "DELETE FROM sessions WHERE length(token) <> 64",
    "CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_store_status ON tickets(store_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_created ON tickets(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_sender ON tickets(lower(from_email))",
    "CREATE INDEX IF NOT EXISTS idx_events_ticket ON ticket_events(ticket_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_login_attempts_created ON login_attempts(created_at)",
]

_JSON_COLUMNS = ("attachments", "warnings", "draft_warnings")
_LIST_COLUMNS = (
    "id, from_email, from_name, subject, intent, order_id, status, ai_confidence, "
    "attachments, warnings, created_at, updated_at"
)
# When the customer wrote. The sender's clock is not trusted beyond the moment the email arrived.
_WRITTEN = "LEAST(email_date, created_at)"
# What each search box choice looks in.
SEARCH_FIELDS = {
    "all": "concat_ws(' ', id::text, from_email, from_name, subject, order_id, intent, ai_summary)",
    "order": "concat_ws(' ', order_id, subject, body)",
    "customer": "concat_ws(' ', from_name, from_email)",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat(timespec="seconds")


@lru_cache
def _pool(url: str) -> ConnectionPool:
    """Open connections are used again, because opening one takes longer than most queries.
    Unused ones are closed, and nothing is sent while the app is idle, so a free database can sleep."""
    pool = ConnectionPool(
        url,
        min_size=0,
        max_size=10,
        max_idle=240,
        timeout=10,
        reconnect_timeout=20,
        # A connection that the database closed meanwhile is replaced before use.
        check=ConnectionPool.check_connection,
        kwargs={
            "row_factory": dict_row,
            "connect_timeout": 10,
            # Neon's pooled address may hand each transaction to another server process.
            "prepare_threshold": None,
            # Notice a dead network within about 30 seconds instead of waiting for many minutes.
            "keepalives_idle": 10,
            "keepalives_interval": 5,
            "keepalives_count": 3,
            "tcp_user_timeout": 30_000,
        },
        open=True,
    )
    atexit.register(pool.close)
    return pool


@contextmanager
def get_conn():
    """One transaction: saved at the end, undone after an error."""
    with _pool(DATABASE_URL).connection() as conn:
        yield conn


def init_db() -> None:
    with get_conn() as conn:
        # One instance upgrades at a time when several start together.
        conn.execute("SELECT pg_advisory_xact_lock(720001)")
        for stmt in SCHEMA_STATEMENTS:
            conn.execute(stmt)


def ping() -> None:
    with get_conn() as conn:
        conn.execute("SELECT 1")


# ---------- tickets ----------

def _encode(fields: dict) -> dict:
    return {
        k: json.dumps(v, ensure_ascii=False) if k in _JSON_COLUMNS and v is not None else v
        for k, v in fields.items()
    }


def _decode(row):
    if row:
        for col in _JSON_COLUMNS:
            if col in row:
                row[col] = json.loads(row[col]) if row[col] else []
    return row


def _insert_event(conn, ticket_id: int, event_type: str, detail: str, actor: str) -> None:
    conn.execute(
        "INSERT INTO ticket_events (ticket_id, event_type, detail, actor, created_at) VALUES (%s, %s, %s, %s, %s)",
        (ticket_id, event_type, detail, actor, now()),
    )


def add_event(ticket_id: int, event_type: str, detail: str = "", actor: str = "system") -> None:
    with get_conn() as conn:
        _insert_event(conn, ticket_id, event_type, detail, actor)


def insert_ticket_safe(data: dict, event_detail: str | None = None) -> tuple[int, bool]:
    data = _encode(data)
    data.setdefault("updated_at", now())
    cols = ", ".join(data.keys())
    marks = ", ".join(["%s"] * len(data))

    with get_conn() as conn:
        row = conn.execute(
            f"INSERT INTO tickets ({cols}) VALUES ({marks}) ON CONFLICT (message_id) DO NOTHING RETURNING id",
            list(data.values()),
        ).fetchone()
        if row:
            if event_detail is not None:
                _insert_event(conn, row["id"], "received", event_detail, "system")
            return int(row["id"]), True

        existing = conn.execute(
            "SELECT id FROM tickets WHERE message_id = %s", (data.get("message_id"),)
        ).fetchone()
        if existing:
            return int(existing["id"]), False
        raise RuntimeError("Ticket insert failed and no existing message_id found")


def transition(
    ticket_id: int,
    from_statuses: tuple[str, ...],
    *,
    event: str | None = None,
    detail: str = "",
    actor: str = "system",
    older_than: str | None = None,
    **fields,
):
    """Changes a ticket only if it is still in one of from_statuses, and records the event
    in the same transaction. Returns the new row, or None if the ticket had moved on.
    Every status change goes through here, so two people or a slow AI run cannot collide."""
    fields = _encode(fields)
    fields["updated_at"] = now()
    sets = ", ".join(f"{k} = %s" for k in fields)
    query = f"UPDATE tickets SET {sets} WHERE id = %s AND status = ANY(%s) AND deleted_at IS NULL"
    args = [*fields.values(), ticket_id, list(from_statuses)]
    if older_than:
        query += " AND updated_at <= %s"
        args.append(older_than)
    with get_conn() as conn:
        row = conn.execute(query + " RETURNING *", args).fetchone()
        if row and event:
            _insert_event(conn, ticket_id, event, detail, actor)
    return _decode(row)


def delete_ticket(ticket_id: int, actor: str) -> bool:
    """Erases the customer's data. The bare row stays so the same email is not imported again,
    and the history keeps who did what and when, without the details."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE tickets SET
                from_email = '', from_name = NULL, to_email = NULL, subject = NULL, body = NULL,
                order_id = NULL, ai_summary = NULL, draft_subject = NULL, draft_body = NULL,
                error_detail = NULL, reviewer_note = NULL, attachments = NULL, warnings = NULL,
                draft_warnings = NULL, deleted_at = %s, updated_at = %s
            WHERE id = %s AND status <> 'sending' AND deleted_at IS NULL
            """,
            (now(), now(), ticket_id),
        )
        if cur.rowcount:
            conn.execute("UPDATE ticket_events SET detail = '' WHERE ticket_id = %s", (ticket_id,))
            _insert_event(conn, ticket_id, "deleted", "", actor)
        return cur.rowcount > 0


def get_ticket(ticket_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM tickets WHERE id = %s AND deleted_at IS NULL", (ticket_id,)
        ).fetchone()
    return _decode(row)


def list_tickets(
    statuses: list[str] | None = None,
    limit: int = 100,
    *,
    intents: tuple[str, ...] = (),
    search: str = "",
    field: str = "all",
    date_from: str | None = None,
    date_to: str | None = None,
    before_id: int | None = None,
    summary_only: bool = False,
):
    query = f"SELECT {_LIST_COLUMNS if summary_only else '*'}, {_WRITTEN} AS written_at FROM tickets WHERE deleted_at IS NULL"
    args: list = []
    if statuses:
        query += " AND status = ANY(%s)"
        args.append(statuses)
    if intents:
        query += " AND intent = ANY(%s)"
        args.append(list(intents))
        if not statuses:
            query += " AND status <> 'no_reply'"  # automatic email is not a customer's request
    if search and field in ("id", "all") and re.fullmatch(r"#?\d+", search) and (field == "id" or search[0] == "#"):
        # "#14" is a ticket number as shown in the list, or an order number.
        number = search.lstrip("#")
        query += " AND (id::text = %s" + (" OR concat_ws(' ', order_id, subject) LIKE %s)" if field == "all" else ")")
        args += [number, f"%{number}%"] if field == "all" else [number]
    elif search and field == "id":
        query += " AND FALSE"
    elif search:
        wanted = search.lstrip("#") if field == "order" else search
        escaped = wanted.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query += f" AND {SEARCH_FIELDS[field]} ILIKE %s"
        args.append(f"%{escaped}%")
    if date_from:
        query += f" AND {_WRITTEN} >= %s"
        args.append(date_from)
    if date_to:
        query += f" AND {_WRITTEN} < %s"
        args.append(date_to)
    if before_id is not None:
        query += " AND id < %s"
        args.append(before_id)
    query += " ORDER BY id DESC LIMIT %s"
    args.append(limit)
    with get_conn() as conn:
        rows = conn.execute(query, args).fetchall()
    return [_decode(r) for r in rows]


def tickets_by_message_id(message_ids: list[str]) -> dict[str, dict]:
    """Finds tickets, deleted ones too. Older rows can hold line breaks inside the id."""
    with get_conn() as conn:
        rows = conn.execute(
            r"SELECT id, regexp_replace(message_id, '\s', '', 'g') AS message_id, deleted_at IS NOT NULL AS deleted "
            r"FROM tickets WHERE regexp_replace(message_id, '\s', '', 'g') = ANY(%s)",
            (message_ids,),
        ).fetchall()
    return {r["message_id"]: r for r in rows}


def related_tickets(ticket: dict) -> list[dict]:
    """The newest other tickets from the same customer address."""
    if "@" not in ticket["from_email"]:
        return []
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, subject, status, created_at FROM tickets "
            "WHERE lower(from_email) = lower(%s) AND id <> %s AND deleted_at IS NULL ORDER BY id DESC LIMIT 5",
            (ticket["from_email"], ticket["id"]),
        ).fetchall()


def count_by_status() -> dict[str, int]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT status, count(*) AS n FROM tickets WHERE deleted_at IS NULL GROUP BY status"
        ).fetchall()
    return {r["status"]: r["n"] for r in rows}


def count_open_by_intent() -> dict[str, int]:
    """Tickets that still need a reply."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT intent, count(*) AS n FROM tickets WHERE deleted_at IS NULL AND intent IS NOT NULL "
            "AND status = ANY(%s) GROUP BY intent", (list(OPEN_STATUSES),)
        ).fetchall()
    return {r["intent"]: r["n"] for r in rows}


def recent_volume(from_email: str, up_to_id: int) -> tuple[int, int]:
    """Tickets in the last hour, up to this one: (from this sender, from everyone)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT count(*) FILTER (WHERE lower(from_email) = lower(%s)) AS sender, count(*) AS total "
            "FROM tickets WHERE created_at > %s AND id <= %s",
            (from_email, ago(hours=1), up_to_id),
        ).fetchone()
    return row["sender"], row["total"]


def stale_ticket_ids(status: str, older_than: str) -> list[int]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM tickets WHERE status = %s AND updated_at <= %s AND deleted_at IS NULL "
            "ORDER BY id LIMIT 200",
            (status, older_than),
        ).fetchall()
    return [r["id"] for r in rows]


def recent_ticket_ids(status: str, since: str) -> list[int]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM tickets WHERE status = %s AND created_at > %s AND deleted_at IS NULL "
            "ORDER BY id DESC LIMIT 50",
            (status, since),
        ).fetchall()
    return [r["id"] for r in rows]


def list_events(ticket_id: int):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM ticket_events WHERE ticket_id = %s ORDER BY id ASC", (ticket_id,)
        ).fetchall()


# ---------- users ----------

def get_user_by_username(username: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE username = %s", (username.strip().lower(),)
        ).fetchone()


def create_user(username: str, password_hash: str, role: str = "viewer") -> int:
    with get_conn() as conn:
        row = conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (%s, %s, %s, %s) RETURNING id",
            (username.strip().lower(), password_hash, role, now()),
        ).fetchone()
        return int(row["id"])


def update_user(username: str, **fields) -> bool:
    """Changes a user and signs them out everywhere, so old sessions never outlive a change."""
    sets = ", ".join(f"{k} = %s" for k in fields)
    with get_conn() as conn:
        row = conn.execute(
            f"UPDATE users SET {sets} WHERE username = %s RETURNING id",
            [*fields.values(), username.strip().lower()],
        ).fetchone()
        if row:
            conn.execute("DELETE FROM sessions WHERE user_id = %s", (row["id"],))
            conn.execute("DELETE FROM known_devices WHERE user_id = %s", (row["id"],))
        return row is not None


def update_user_password(username: str, password_hash: str) -> bool:
    return update_user(username, password_hash=password_hash)


def list_users():
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, username, role, is_active, totp_secret IS NOT NULL AS two_factor, created_at "
            "FROM users ORDER BY id ASC"
        ).fetchall()


def use_totp_step(user_id: int, step: int) -> bool:
    """Accepts each one-time code once."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE users SET totp_last_step = %s WHERE id = %s AND coalesce(totp_last_step, 0) < %s",
            (step, user_id, step),
        )
        return cur.rowcount > 0


# ---------- login limits ----------

def register_login_attempt(username: str, ip: str, limits: dict, known_device: bool = False) -> bool:
    """Counts this attempt and returns False when a limit is reached. The count and the insert
    are one locked step, so many requests at once cannot slip past the limit.
    The account-wide limit skips known devices, or a stranger could lock a user out on purpose."""
    with get_conn() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(720002)")
        conn.execute("DELETE FROM login_attempts WHERE created_at <= %s", (ago(minutes=limits["minutes"]),))
        row = conn.execute(
            "SELECT count(*) FILTER (WHERE username = %(u)s AND ip = %(ip)s) AS pair, "
            "count(*) FILTER (WHERE username = %(u)s) AS account, "
            "count(*) FILTER (WHERE ip = %(ip)s) AS address FROM login_attempts",
            {"u": username, "ip": ip},
        ).fetchone()
        if any(row[k] >= limits[k] for k in (("pair", "address") if known_device else ("pair", "account", "address"))):
            return False
        conn.execute(
            "INSERT INTO login_attempts (username, ip, created_at) VALUES (%s, %s, %s)",
            (username, ip, now()),
        )
        return True


def clear_login_attempts(username: str, ip: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM login_attempts WHERE username = %s AND ip = %s", (username, ip))


def is_known_device(token_hash: str, username: str, since: str) -> bool:
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM known_devices d JOIN users u ON u.id = d.user_id "
            "WHERE d.token = %s AND u.username = %s AND d.created_at > %s",
            (token_hash, username, since),
        ).fetchone() is not None


def add_known_device(token_hash: str, user_id: int, expired_before: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM known_devices WHERE created_at <= %s", (expired_before,))
        conn.execute("INSERT INTO known_devices (token, user_id, created_at) VALUES (%s, %s, %s)",
                     (token_hash, user_id, now()))


# ---------- sessions ----------

def create_session(token_hash: str, user_id: int, username: str, expires_at: str, user_agent: str = "") -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at <= %s", (now(),))
        conn.execute(
            "INSERT INTO sessions (token, user_id, username, created_at, expires_at, user_agent) VALUES (%s, %s, %s, %s, %s, %s)",
            (token_hash, user_id, username, now(), expires_at, user_agent),
        )


def get_session(token_hash: str):
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT s.user_id, s.username, s.created_at, s.expires_at, u.role
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = %s AND s.expires_at > %s AND u.is_active = 1
            """,
            (token_hash, now()),
        ).fetchone()


def delete_session(token_hash: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token = %s", (token_hash,))
