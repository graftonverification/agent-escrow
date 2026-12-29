from __future__ import annotations

import hashlib
import hmac
import json
import os as _os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .safe_json import arguments_digest

DB_PATH: Path = Path(_os.environ.get("DB_PATH") or Path(__file__).parent / "escrow.db")

# One shared connection; every statement (reads included) goes through _lock
# because sync routes run in FastAPI's threadpool while async routes run on
# the event loop thread.
_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_in_transaction = False  # guarded by _lock

# The calls that wait for a decision, as this process knows them.  Somebody who can write to the
# database can let a call that ran wait again, and delete every trace of it there; this they
# cannot change.  It only ever refuses a decision.  A restart rejects what waits, so memory is enough.
_waiting: set[str] = set()
_decided: set[str] = set()  # in the transaction that is open; guarded by _lock

# How much of an upstream answer the reviewer pages show.
_MAX_RESULT_CHARS = 20_000


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.row_factory = sqlite3.Row
    return _conn


# Backward-compatible alias expected by the initial design document.
def get_db() -> sqlite3.Connection:
    return get_conn()


def _query(sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    conn = get_conn()
    with _lock:
        return conn.execute(sql, params).fetchall()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """Everything written inside is stored together, or not at all.  Blocks may be nested.

    BEGIN IMMEDIATE takes SQLite's write lock before the first read, so another process (the
    command line that registers signing keys, for one) cannot write between reading the last
    hash of the audit chain and adding the next entry.

    Never `await` inside: the lock belongs to the thread, so every other request on the event
    loop would join this transaction.
    """
    global _in_transaction
    conn = get_conn()
    with _lock:
        if _in_transaction:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        _in_transaction = True
        try:
            yield conn
            conn.commit()
            _waiting.difference_update(_decided)
        except BaseException:
            conn.rollback()
            raise
        finally:
            _decided.clear()
            _in_transaction = False


@contextmanager
def no_waiting() -> Iterator[None]:
    """Inside, a write fails at once when another program holds the database.

    Usually it waits up to five seconds, and nothing else in the proxy runs meanwhile.
    """
    conn = get_conn()
    with _lock:
        usual = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            yield
        finally:
            conn.execute(f"PRAGMA busy_timeout = {usual}")


def ensure_db() -> None:
    conn = get_conn()
    with _lock:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS pending_actions (
                id               TEXT PRIMARY KEY,
                rpc_id           TEXT NOT NULL,
                tool_name        TEXT NOT NULL,
                category         TEXT NOT NULL,
                risk_level       TEXT NOT NULL,
                reason           TEXT,
                raw_arguments    TEXT NOT NULL,
                status           TEXT NOT NULL,
                rejection_reason TEXT,
                submitted_by     TEXT,
                resolved_by      TEXT,
                created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                resolved_at      TEXT,
                execution_status TEXT,
                execution_result TEXT,
                executed_at      TEXT,
                hold_mode        TEXT,
                rpc_payload      TEXT,
                session_id       TEXT,
                extra_inputs     TEXT,
                hold_rule        TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_pending_actions_status ON pending_actions(status);
            CREATE INDEX IF NOT EXISTS idx_pending_actions_created_at ON pending_actions(created_at);

            CREATE TABLE IF NOT EXISTS audit_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type  TEXT NOT NULL,
                action_id   TEXT,
                actor       TEXT,
                ip_address  TEXT,
                detail      TEXT,
                created_at  TEXT NOT NULL,
                prev_hash   TEXT,
                hash        TEXT
            );
            CREATE TABLE IF NOT EXISTS agent_keys (
                keyid          TEXT PRIMARY KEY,
                label          TEXT NOT NULL,
                public_key     TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                revoked_at     TEXT,
                revoked_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS agent_nonces (
                keyid      TEXT NOT NULL,
                nonce      TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (keyid, nonce)
            );
            CREATE INDEX IF NOT EXISTS idx_audit_log_action_id  ON audit_log(action_id);
            CREATE INDEX IF NOT EXISTS idx_audit_log_event_type ON audit_log(event_type);
            CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON audit_log(created_at);
        """)
        conn.commit()
        for migration in (
            "ALTER TABLE pending_actions ADD COLUMN resolved_by TEXT",
            "ALTER TABLE pending_actions ADD COLUMN submitted_by TEXT",
            "ALTER TABLE pending_actions ADD COLUMN execution_status TEXT",
            "ALTER TABLE pending_actions ADD COLUMN execution_result TEXT",
            "ALTER TABLE pending_actions ADD COLUMN executed_at TEXT",
            "ALTER TABLE pending_actions ADD COLUMN hold_mode TEXT",
            "ALTER TABLE pending_actions ADD COLUMN rpc_payload TEXT",
            "ALTER TABLE pending_actions ADD COLUMN session_id TEXT",
            "ALTER TABLE pending_actions ADD COLUMN extra_inputs TEXT",
            "ALTER TABLE pending_actions ADD COLUMN hold_rule TEXT",
            "ALTER TABLE audit_log ADD COLUMN prev_hash TEXT",
            "ALTER TABLE audit_log ADD COLUMN hash TEXT",
        ):
            try:
                conn.execute(migration)
                conn.commit()
            except sqlite3.OperationalError:
                pass  # column already exists


def init_db() -> None:
    global _conn
    _conn = None  # force reconnect so DB_PATH changes take effect in tests
    ensure_db()


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def insert_action(
    *,
    action_id: str,
    rpc_id: str,
    tool_name: str,
    category: str,
    risk_level: str,
    reason: str,
    args: dict[str, Any],
    submitted_by: str | None = None,
    hold_mode: str = "wait",
    rpc_payload: dict[str, Any] | None = None,
    session_id: str | None = None,
    extra_inputs: dict[str, Any] | None = None,
    hold_rule: str | None = None,
    ip_address: str | None = None,
) -> None:
    """Store a held action and its `action.created` audit entry, both or neither.

    The entry carries a fingerprint of everything stored here, so a later change to the
    stored action shows (`record_problem`).

    rpc_payload and session_id are kept so an async-mode action can be sent upstream
    later, after approval.

    `extra_inputs` is everything other than `arguments` that will reach the
    upstream tool if this call is approved (MRTR's `inputResponses` and
    `requestState`, and the names of any mirrored `Mcp-Param-*` headers), so an
    approval is an approval of the whole input.  NULL when there is none, which
    is every call a 2025-era client makes.

    `hold_rule` is the rule that held the call, for the reviewer.  NULL when the
    name of the tool alone was the reason."""
    row = {
        "id": action_id,
        "rpc_id": str(rpc_id),
        "tool_name": tool_name,
        "category": category,
        "risk_level": risk_level,
        "reason": reason,
        "raw_arguments": json.dumps(args),
        "submitted_by": submitted_by,
        "created_at": _utcnow(),
        "hold_mode": hold_mode,
        "rpc_payload": json.dumps(rpc_payload) if rpc_payload is not None else None,
        "session_id": session_id,
        "extra_inputs": json.dumps(extra_inputs, sort_keys=True) if extra_inputs else None,
        "hold_rule": hold_rule,
    }
    detail: dict[str, Any] = {
        "tool_name": tool_name,
        "risk_level": risk_level,
        "category": category,
        "hold_mode": hold_mode,
        # The same value as in an approval receipt: it says which arguments were asked for.
        "arguments_sha256": arguments_digest(args),
        "record_sha256": _fingerprint(row),
    }
    if extra_inputs:
        detail["extra_inputs"] = extra_inputs
    if hold_rule:
        detail["rule"] = hold_rule
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO pending_actions (
                id, rpc_id, tool_name, category, risk_level, reason, raw_arguments, submitted_by,
                created_at, hold_mode, rpc_payload, session_id, extra_inputs, hold_rule, status
            ) VALUES (
                :id, :rpc_id, :tool_name, :category, :risk_level, :reason, :raw_arguments, :submitted_by,
                :created_at, :hold_mode, :rpc_payload, :session_id, :extra_inputs, :hold_rule, 'PENDING'
            )
            """,
            row,
        )
        insert_audit_log(
            "action.created", action_id=action_id, actor=submitted_by, ip_address=ip_address, detail=detail
        )
        _waiting.add(action_id)


def is_waiting(action_id: str) -> bool:
    """Whether this process holds the call and nobody has decided it, whatever the database says."""
    return action_id in _waiting


def stop_waiting(action_id: str) -> None:
    """The request that waited for the decision is over: from now on nobody can approve it, also
    if that could not be stored."""
    _waiting.discard(action_id)


def list_expired_async(older_than_seconds: float) -> list[dict[str, Any]]:
    """PENDING async-mode actions created more than `older_than_seconds` ago."""
    rows = _query(
        "SELECT id, tool_name FROM pending_actions WHERE status = 'PENDING' AND hold_mode = 'async' "
        "AND (julianday('now') - julianday(created_at)) * 86400.0 > ?",
        (older_than_seconds,),
    )
    return [dict(r) for r in rows]


def update_action_status(
    action_id: str,
    status: str,
    rejection_reason: str | None = None,
    resolved_by: str | None = None,
    *,
    event: str | None = None,
    actor: str | None = None,
    ip_address: str | None = None,
    detail: dict[str, Any] | None = None,
    on_hold: bool = True,
) -> bool:
    """Decide an action, only if it is still PENDING.  Returns True if this call decided it.

    The decision and its audit entry are stored together or not at all, so no caller can
    act on a decision that is not in the log.  Without `event` it is a reviewer's decision:
    `action.approved` or `action.rejected`, made by `resolved_by`.

    A call is decided once, and while this process holds it.  If the log has a decision, or the
    process does not know the call, and it waits all the same, somebody put it back, and another
    decision would make it look right again.  `on_hold=False` is for the end of a hold: the agent
    has left, or the proxy was restarted.
    """
    if event is None:
        event = "action.approved" if status == "APPROVED" else "action.rejected"
        detail = {"rejection_reason": rejection_reason} if rejection_reason else None
    now = _utcnow()
    with transaction() as conn:
        if _logged(action_id).status != "PENDING" or (on_hold and not is_waiting(action_id)):
            return False
        cur = conn.execute(
            """
            UPDATE pending_actions
            SET status = ?, rejection_reason = ?, resolved_by = ?, resolved_at = ?
            WHERE id = ? AND status = 'PENDING'
            """,
            (status, rejection_reason, resolved_by, now, action_id),
        )
        if cur.rowcount == 0:
            return False
        insert_audit_log(
            event,
            action_id=action_id,
            actor=actor or resolved_by,
            ip_address=ip_address,
            detail=detail,
            created_at=now,
        )
        _decided.add(action_id)
    return True


def record_execution(
    action_id: str,
    status: str,
    result: Any,
    *,
    event: str | None = None,
    actor: str | None = None,
    ip_address: str | None = None,
    detail: dict[str, Any] | None = None,
) -> bool:
    """Store what happened when an approved action was sent upstream, with its audit entry.

    status is SUCCEEDED, FAILED or UNKNOWN: sent, and then either no usable answer came
    back or the proxy was interrupted before the upstream answered, so it may have run.
    The upstream response is stored as JSON.  In async mode the agent collects it from
    here, so it is kept whole; in wait mode the agent has already had it, and it is cut to
    keep the table small.

    Like a decision, an outcome is stored once.  If the log has one, somebody cleared it here:
    then nothing is stored, and this returns False.
    """
    text = json.dumps(result, default=str)
    with transaction() as conn:
        if _logged(action_id).outcome is not None:
            return False
        conn.execute(
            "UPDATE pending_actions SET execution_status = ?, executed_at = ?,"
            " execution_result = CASE hold_mode WHEN 'async' THEN ? ELSE ? END WHERE id = ?",
            (status, _utcnow(), text, _shortened(text), action_id),
        )
        insert_audit_log(
            event or {"SUCCEEDED": "action.executed", "FAILED": "action.execution_failed"}.get(status, _NO_ANSWER),
            action_id=action_id,
            actor=actor,
            ip_address=ip_address,
            detail=detail,
        )
    return True


def _shortened(text: str) -> str:
    return text if len(text) <= _MAX_RESULT_CHARS else text[:_MAX_RESULT_CHARS] + "…[truncated]"


def approved_without_outcome() -> list[dict[str, Any]]:
    """Approved actions with no record of what happened when they were sent.

    At start, this is what a proxy that was killed left behind.  Rows without a hold mode
    are from versions that did not record outcomes at all.
    """
    rows = _query(
        "SELECT id, tool_name FROM pending_actions "
        "WHERE status = 'APPROVED' AND execution_status IS NULL AND hold_mode IS NOT NULL"
    )
    return [dict(r) for r in rows]


def find_pending_wait_actions(submitted_by: str | None, session_id: str | None, rpc_id: str) -> list[dict[str, Any]]:
    """PENDING wait-mode actions this agent submitted with this JSON-RPC id in this session.

    `IS` also matches NULL with NULL: a call made without a session id is only found by
    a request without one.
    """
    rows = _query(
        "SELECT id, tool_name FROM pending_actions WHERE status = 'PENDING' AND hold_mode = 'wait' "
        "AND rpc_id = ? AND submitted_by IS ? AND session_id IS ?",
        (rpc_id, submitted_by, session_id),
    )
    return [dict(r) for r in rows]


def get_action(action_id: str) -> dict[str, Any] | None:
    rows = _query("SELECT * FROM pending_actions WHERE id = ?", (action_id,))
    return dict(rows[0]) if rows else None


def count_pending() -> int:
    rows = _query("SELECT COUNT(*) FROM pending_actions WHERE status='PENDING'")
    return rows[0][0] if rows else 0


def reject_stale_pending(reason: str) -> list[str]:
    """Mark all PENDING rows as REJECTED, with an audit entry for each. Called on startup
    when in-memory waiters are gone.  Returns the ids that were rejected.

    NOTE: this assumes a single proxy process owns the database.  Running
    several instances against one database is not supported yet.
    """
    with transaction() as conn:
        rows = conn.execute("SELECT id, tool_name FROM pending_actions WHERE status='PENDING'").fetchall()
        return [
            row["id"]
            for row in rows
            if update_action_status(
                row["id"],
                "REJECTED",
                reason,
                resolved_by="system",
                event="action.cancelled",
                detail={"tool_name": row["tool_name"], "why": "server_restarted"},
                on_hold=False,
            )
        ]


# ---------------------------------------------------------------------------
# Agent signing keys
# ---------------------------------------------------------------------------


def add_agent_key(keyid: str, label: str, public_key: str) -> bool:
    """Register a public key. False if that key is already registered."""
    with transaction() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO agent_keys (keyid, label, public_key, created_at) VALUES (?, ?, ?, ?)",
            (keyid, label, public_key, _utcnow()),
        )
    return cur.rowcount > 0


def get_agent_key(keyid: str) -> dict[str, Any] | None:
    rows = _query("SELECT * FROM agent_keys WHERE keyid = ?", (keyid,))
    return dict(rows[0]) if rows else None


def list_agent_keys() -> list[dict[str, Any]]:
    return [dict(r) for r in _query("SELECT * FROM agent_keys ORDER BY created_at")]


def revoke_agent_key(keyid: str, reason: str) -> bool:
    """Revoke a key that is in use. False if there is no such key, or it is already revoked."""
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE agent_keys SET revoked_at = ?, revoked_reason = ? WHERE keyid = ? AND revoked_at IS NULL",
            (_utcnow(), reason, keyid),
        )
    return cur.rowcount > 0


def use_agent_nonce(keyid: str, nonce: str, expires_at: int) -> bool:
    """Record that a signed request was used. False if it was used before.

    The database decides: the primary key lets exactly one request through, even if two
    arrive together. Nonces past their expiry are cleared as new ones come in.
    """
    with transaction() as conn:
        conn.execute("DELETE FROM agent_nonces WHERE expires_at < ?", (int(time.time()),))
        cur = conn.execute(
            "INSERT OR IGNORE INTO agent_nonces (keyid, nonce, expires_at) VALUES (?, ?, ?)",
            (keyid, nonce, int(expires_at)),
        )
    return cur.rowcount > 0


# `resolved_by` when nobody with a key decided: the proxy's own rejections, and a request with no
# known key.  A person or an agent cannot have these labels (see auth.key_mistakes).
NOT_A_REVIEWER = ("", "system", "unknown")

# Internal columns never returned by the reviewer API.
_PRIVATE_COLUMNS = ("rpc_payload", "session_id")


def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    for col in _PRIVATE_COLUMNS:
        item.pop(col, None)
    if isinstance(item.get("execution_result"), str):
        item["execution_result"] = _shortened(item["execution_result"])
    try:
        item["raw_arguments"] = json.loads(item["raw_arguments"])
    except (TypeError, json.JSONDecodeError):
        item["raw_arguments"] = {}
    # Rows stored before this column existed have no extra inputs.
    try:
        item["extra_inputs"] = json.loads(item["extra_inputs"]) if item.get("extra_inputs") else {}
    except (TypeError, json.JSONDecodeError):
        item["extra_inputs"] = {}
    return item


def get_pending_actions() -> list[dict[str, Any]]:
    """The calls that wait for a reviewer.  `problem` says why one cannot be approved.

    It is checked here too, not only on approval: a call that was changed while it was
    looked at and changed back afterwards must not be approved for what it said meanwhile.
    """
    # Under the lock, so that a decision made meanwhile is not taken for a difference.
    with _lock:
        rows = _query("SELECT * FROM pending_actions WHERE status = 'PENDING' ORDER BY created_at ASC")
        return [{**_decode_row(r), "problem": record_problem(dict(r))} for r in rows]


def get_resolved_history(limit: int = 20) -> list[dict[str, Any]]:
    """Without reading more of an answer than is shown: in async mode one can be megabytes long."""
    limit = max(1, min(int(limit), 1000))
    columns = ", ".join(c for c in (*_FIXED_COLUMNS, *_RESULT_COLUMNS) if c not in _PRIVATE_COLUMNS)
    with _lock:
        rows = _query(
            f"SELECT rowid AS _rowid, {columns}, execution_result IS NOT NULL AS execution_result "  # noqa: S608 (fixed names)
            "FROM pending_actions WHERE status != 'PENDING' ORDER BY resolved_at DESC LIMIT ?",
            (limit,),
        )
        items = []
        for row in rows:
            item = _decode_row(row)
            rowid = item.pop("_rowid")
            item["execution_result"] = _start_of_answer(rowid) if item["execution_result"] else None
            items.append(item)
    return items


def _start_of_answer(rowid: int) -> str:
    with get_conn().blobopen("pending_actions", "execution_result", rowid, readonly=True) as stored:
        start = stored.read(4 * (_MAX_RESULT_CHARS + 1))  # a character takes four bytes at most
    return _shortened(start.decode("utf-8", "ignore"))


# ---------------------------------------------------------------------------
# Audit log — append-only, hash-chained
# ---------------------------------------------------------------------------
# Each row stores prev_hash (the previous row's hash) and
#   hash = HMAC-SHA256(key, prev_hash + canonical JSON of the row)
# with key = ESCROW_AUDIT_KEY (plain SHA-256 if unset).  Editing or deleting
# any row breaks every hash after it, which verify_audit_chain() detects.
# With ESCROW_AUDIT_KEY set, someone with write access to the database but not
# the key cannot rebuild a valid chain.
#
# Nothing comes after the newest rows, so the chain alone does not miss them.  The ids do:
# SQLite never uses one twice and remembers the last one it gave out.  Someone who also
# resets that counter, or puts back an older copy of the whole database, leaves no trace in
# the database at all.  Only a checkpoint kept outside shows that.

_AUDIT_FIELDS = ("event_type", "action_id", "actor", "ip_address", "detail", "created_at")


def _audit_digest(prev_hash: str, fields: dict[str, Any]) -> str:
    canonical = json.dumps({k: fields.get(k) for k in _AUDIT_FIELDS}, sort_keys=True, separators=(",", ":"))
    msg = (prev_hash + canonical).encode()
    key = _os.environ.get("ESCROW_AUDIT_KEY", "")
    if key:
        return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()
    return hashlib.sha256(msg).hexdigest()


def insert_audit_log(
    event_type: str,
    *,
    action_id: str | None = None,
    actor: str | None = None,
    ip_address: str | None = None,
    detail: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> None:
    fields = {
        "event_type": event_type,
        "action_id": action_id,
        "actor": actor,
        "ip_address": ip_address,
        "detail": json.dumps(detail, sort_keys=True, default=str) if detail is not None else None,
        "created_at": created_at or _utcnow(),
    }
    with transaction() as conn:
        last = conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = last[0] if last and last[0] else ""
        digest = _audit_digest(prev_hash, fields)
        conn.execute(
            """INSERT INTO audit_log
               (event_type, action_id, actor, ip_address, detail, created_at, prev_hash, hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (*(fields[k] for k in _AUDIT_FIELDS), prev_hash, digest),
        )


def audit_key_fits() -> bool:
    """Whether the newest entry was written with the ESCROW_AUDIT_KEY this process has."""
    newest = _query("SELECT * FROM audit_log ORDER BY id DESC LIMIT 1")
    return not newest or _untouched(dict(newest[0]))


def audit_head() -> dict[str, Any]:
    """The latest hashed audit row: {"last_id", "hash", "rows"}. `hash` is None if there is none."""
    with _lock:
        last = (
            get_conn()
            .execute("SELECT id, hash FROM audit_log WHERE hash IS NOT NULL ORDER BY id DESC LIMIT 1")
            .fetchone()
        )
        rows = get_conn().execute("SELECT COUNT(*) FROM audit_log WHERE hash IS NOT NULL").fetchone()[0]
    if last is None:
        return {"last_id": None, "hash": None, "rows": 0}
    return {"last_id": last[0], "hash": last[1], "rows": rows}


def _untouched(entry: dict[str, Any]) -> bool:
    """True if this one entry still has the content it was hashed with."""
    return entry["hash"] is not None and _audit_digest(entry["prev_hash"] or "", entry) == entry["hash"]


@dataclass(slots=True)
class _ChainCheck:
    """Goes through entries in their order and notes the first that was changed or is missing."""

    next_id: int = 1
    prev: str | None = ""  # the hash of the entry before
    first_bad: int | None = None
    checked: int = 0

    def add(self, entry: dict[str, Any]) -> bool:
        """Returns True if this one entry still says what it was hashed with."""
        if entry["id"] != self.next_id:
            self.first_bad = self.first_bad or self.next_id
        self.next_id = entry["id"] + 1
        untouched = _untouched(entry)
        if untouched and entry["prev_hash"] == self.prev:
            self.checked += 1
        else:
            self.first_bad = self.first_bad or entry["id"]
        self.prev = entry["hash"]
        return untouched

    def end(self, conn: sqlite3.Connection) -> None:
        last_given = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'audit_log'").fetchone()
        if last_given and last_given[0] >= self.next_id:
            self.first_bad = self.first_bad or self.next_id


@contextmanager
def _snapshot() -> Iterator[sqlite3.Connection]:
    """A connection of its own: it sees all tables as they are at one moment, and does not keep
    the proxy waiting while a long log is read."""
    with closing(sqlite3.connect(str(DB_PATH))) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield conn


def verify_audit_chain() -> dict[str, Any]:
    """Recompute the chain, look for missing entries, and compare every action with the log.

    Returns {"ok", "checked", "first_bad_id", "changed_actions", "actions_not_covered"}.
    `first_bad_id` is the first entry that was changed, is missing or has no hash.  An entry
    without one proves nothing: whoever can write to the database can empty that column, so it
    does not count as "from before entries were hashed".  `changed_actions` are
    the actions that no longer say what the log says.  `actions_not_covered` counts the ones
    held by a version that kept no fingerprint: nothing can be said about those.
    """
    chain = _ChainCheck()
    logged: dict[str, _Logged] = {}
    changed: list[dict[str, str]] = []
    not_covered = 0
    with _snapshot() as conn:
        for entry in map(dict, conn.execute("SELECT * FROM audit_log ORDER BY id ASC")):
            if chain.add(entry) and entry["action_id"]:
                logged.setdefault(entry["action_id"], _Logged()).add(entry)
        chain.end(conn)
        for action in map(dict, conn.execute("SELECT * FROM pending_actions ORDER BY created_at")):
            problem = logged.get(action["id"], _Logged()).problem(action)
            if problem == NOT_COVERED:
                not_covered += 1
            elif problem:
                changed.append({"action_id": action["id"], "problem": problem})
    return {
        "ok": chain.first_bad is None and not changed,
        "checked": chain.checked,
        "first_bad_id": chain.first_bad,
        "changed_actions": changed,
        "actions_not_covered": not_covered,
    }


# ---------------------------------------------------------------------------
# Comparing an action with the audit log
# ---------------------------------------------------------------------------
# The action table is an ordinary table: someone who can write to the database can change the
# amount of a payment after a reviewer approved it.  The log shows it, because its entries are
# hashed with a key that is not in the database (ESCROW_AUDIT_KEY).  So the entry written when
# a call is held carries a fingerprint of everything stored with it, and nothing relies on a
# stored call before `record_problem` has compared the two: not an approval, not the sending
# of the call, not a receipt.

# Written when the call is held and never changed afterwards.  A new column belongs here,
# unless it says something about the decision or the outcome.
_FIXED_COLUMNS = (
    "id",
    "rpc_id",
    "tool_name",
    "category",
    "risk_level",
    "reason",
    "raw_arguments",
    "submitted_by",
    "created_at",
    "hold_mode",
    "rpc_payload",
    "session_id",
    "extra_inputs",
    "hold_rule",
)

# Written with the decision and with the outcome.  The answer itself (`execution_result`) is not here.
_RESULT_COLUMNS = ("status", "rejection_reason", "resolved_by", "resolved_at", "execution_status", "executed_at")

# The entries that decide an action, and the status each one gives.
_DECISIONS = {
    "action.approved": "APPROVED",
    "action.rejected": "REJECTED",
    "action.timeout": "REJECTED",
    "action.cancelled": "REJECTED",
}

# The entries that say what happened when it was sent, and the outcome each one gives.
_NO_ANSWER = "action.execution_unknown"
_OUTCOMES = {
    "action.executed": "SUCCEEDED",
    "action.execution_failed": "FAILED",
    "action.not_sent": "FAILED",
    _NO_ANSWER: "UNKNOWN",
    "action.execution_interrupted": "UNKNOWN",
}

NOT_COVERED = "the call was held by an older version, which kept no fingerprint of it"


def _fingerprint(action: dict[str, Any]) -> str:
    stored = json.dumps([action[column] for column in _FIXED_COLUMNS], separators=(",", ":"))
    return hashlib.sha256(stored.encode()).hexdigest()


@dataclass(slots=True)
class _Logged:
    """What the audit log says about one action."""

    held: bool = False
    fingerprint: str | None = None
    status: str = "PENDING"
    resolved_by: str | None = None
    resolved_at: str | None = None
    outcome: str | None = None
    repeated: bool = False

    def add(self, entry: dict[str, Any]) -> None:
        event = entry["event_type"]
        if event == "action.created":
            self.held = True
            self.fingerprint = json.loads(entry["detail"] or "{}").get("record_sha256")
        elif event in _DECISIONS:
            self.repeated = self.repeated or self.status != "PENDING"
            self.status = _DECISIONS[event]
            # In a timeout or a withdrawal no reviewer acted; the action then says "system".
            self.resolved_by = entry["actor"] if event in ("action.approved", "action.rejected") else "system"
            self.resolved_at = entry["created_at"]
        elif event in _OUTCOMES:
            self.repeated = self.repeated or self.outcome is not None
            self.outcome = _OUTCOMES[event]

    def problem(self, action: dict[str, Any]) -> str | None:
        if self.fingerprint is not None and self.fingerprint != _fingerprint(action):
            return "the call was changed after it was held"
        return self.result_problem(action)

    def result_problem(self, action: dict[str, Any]) -> str | None:
        if not self.held:
            return "the audit log has no entry for this call, or that entry was changed"
        if self.fingerprint is None:
            return NOT_COVERED
        if self.repeated:
            return "the audit log has more than one decision or outcome for this call"
        if action["status"] == "PENDING" and self.status != "PENDING":
            return f"the audit log shows that it was already {self.status.lower()}"
        if (action["status"], action["resolved_by"], action["resolved_at"]) != (
            self.status,
            self.resolved_by,
            self.resolved_at,
        ):
            return "the audit log does not show the decision that is stored with the call"
        if action["execution_status"] != self.outcome:
            return "the audit log does not show the outcome that is stored with the call"
        return None


def record_problem(action: dict[str, Any]) -> str | None:
    """Why this action (a whole row, from `get_action`) cannot be relied on.  None if it can.

    Outside the event loop, read the row and call this in one `transaction()`.
    """
    return _logged(action["id"]).problem(action) or _not_on_hold(action)


def result_problem(action: dict[str, Any]) -> str | None:
    """The same for the decision and the outcome only: may its agent be told what the row says?"""
    problem = _logged(action["id"]).result_problem(action)
    return _not_on_hold(action) if problem in (None, NOT_COVERED) else problem


def _not_on_hold(action: dict[str, Any]) -> str | None:
    """A call that waits in the database only.  It was put back after its decision, and with its
    entries deleted the log does not show that; or its agent has left and that is not stored yet."""
    if action["status"] == "PENDING" and not is_waiting(action["id"]):
        return "the proxy does not hold this call any more"
    return None


def _logged(action_id: str) -> _Logged:
    logged = _Logged()
    for entry in map(dict, _query("SELECT * FROM audit_log WHERE action_id = ? ORDER BY id", (action_id,))):
        if _untouched(entry):
            logged.add(entry)
    return logged


def approved_from(action_id: str) -> str | None:
    """The network address the approval of this action came from."""
    rows = _query(
        "SELECT ip_address FROM audit_log WHERE action_id = ? AND event_type = 'action.approved' ORDER BY id DESC",
        (action_id,),
    )
    return rows[0][0] if rows else None


def _audit_filter(
    action_id: str | None = None, event_type: str | None = None, since: str | None = None, until: str | None = None
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if action_id:
        clauses.append("action_id = ?")
        params.append(action_id)
    if event_type:
        clauses.append("event_type = ?")
        params.append(event_type)
    if since:
        clauses.append("created_at >= ?")
        params.append(since)
    if until:
        # Compared only as far as `until` goes, so that a date means the whole of that day (UTC).
        clauses.append("substr(created_at, 1, length(?)) <= ?")
        params += [until, until]
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def _decode_entry(row: sqlite3.Row) -> dict[str, Any]:
    entry = dict(row)
    if entry.get("detail"):
        try:
            entry["detail"] = json.loads(entry["detail"])
        except (TypeError, json.JSONDecodeError):
            pass
    return entry


def get_audit_log(limit: int = 50, action_id: str | None = None, event_type: str | None = None) -> list[dict[str, Any]]:
    """The newest entries, newest first."""
    where, params = _audit_filter(action_id, event_type)
    params.append(max(1, min(int(limit), 100_000)))
    # `where` only joins the fixed clauses above; every value is a bound parameter.
    rows = _query(f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ?", params)  # noqa: S608
    return [_decode_entry(row) for row in rows]


def audit_log_pages(
    since: str | None = None, until: str | None = None, limit: int | None = None
) -> Iterator[list[dict[str, Any]]]:
    """Every entry in that time, oldest first; with `limit`, only the newest ones.

    A page at a time, so a log of any length can be exported without loading it whole.
    """
    where, params = _audit_filter(since=since, until=until)
    last_id = 0
    if limit is not None:
        newest = f"SELECT id FROM audit_log {where} ORDER BY id DESC LIMIT ?"  # noqa: S608 (as above)
        last_id = (_query(f"SELECT MIN(id) FROM ({newest})", [*params, limit])[0][0] or 1) - 1  # noqa: S608
    page = f"SELECT * FROM audit_log {where or 'WHERE 1'} AND id > ? ORDER BY id LIMIT 1000"  # noqa: S608
    while rows := _query(page, [*params, last_id]):
        yield [_decode_entry(row) for row in rows]
        last_id = rows[-1]["id"]
