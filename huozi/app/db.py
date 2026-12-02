"""SQLite 台账：一副字版一个库，多单并存；每单带单调版本号。

并发模型
--------
SQLite 开 WAL；写事务统一 BEGIN IMMEDIATE，遇 SQLITE_BUSY/locked 重试。
版本号 version 在每次记实借 / 报工后 +1，核算结果标注该版本，
且核算在单个只读事务的同一快照内读取散字与待改行。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

DB_PATH = os.environ.get("HUOZI_DB", "/data/huozi.db")

_BUSY_RETRIES = 20
_BUSY_SLEEP = 0.05


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path or DB_PATH,
        timeout=10.0,
        isolation_level=None,  # 手动事务
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    conn = _connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id    TEXT PRIMARY KEY,
                title       TEXT,
                version     INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS order_lines (
                order_id    TEXT NOT NULL REFERENCES orders(order_id),
                line_index  INTEGER NOT NULL,
                original    TEXT NOT NULL,   -- JSON 序列
                revised     TEXT NOT NULL,
                changed     INTEGER NOT NULL,
                status      TEXT NOT NULL,   -- untouched / pending / done
                completed_at TEXT,
                PRIMARY KEY (order_id, line_index)
            );
            CREATE TABLE IF NOT EXISTS ledger_pieces (
                order_id    TEXT NOT NULL REFERENCES orders(order_id),
                type_id     TEXT NOT NULL,
                loose       INTEGER NOT NULL,  -- 散字现存
                borrowed    INTEGER NOT NULL DEFAULT 0, -- 累计实借
                PRIMARY KEY (order_id, type_id)
            );
            CREATE TABLE IF NOT EXISTS ledger_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id    TEXT NOT NULL REFERENCES orders(order_id),
                version     INTEGER NOT NULL,
                kind        TEXT NOT NULL,   -- create / borrow / report_done / report_reject
                payload     TEXT NOT NULL,
                created_at  TEXT NOT NULL
            );
            """
        )
    finally:
        conn.close()


@contextmanager
def get_conn(db_path: Optional[str] = None) -> Iterator[sqlite3.Connection]:
    conn = _connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE 写事务，锁冲突重试，提交/回滚由本上下文负责。"""
    last_err: Optional[Exception] = None
    for _ in range(_BUSY_RETRIES):
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:  # database is locked
            last_err = exc
            time.sleep(_BUSY_SLEEP)
    else:  # pragma: no cover - 极端锁竞争
        raise last_err  # type: ignore[misc]
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


# ---------- 读助手 ----------

def get_order_row(conn: sqlite3.Connection, order_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()


def get_lines(conn: sqlite3.Connection, order_id: str) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM order_lines WHERE order_id = ? ORDER BY line_index",
        (order_id,),
    ).fetchall()


def get_ledger(conn: sqlite3.Connection, order_id: str) -> Dict[str, Dict[str, int]]:
    rows = conn.execute(
        "SELECT type_id, loose, borrowed FROM ledger_pieces WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    return {r["type_id"]: {"loose": r["loose"], "borrowed": r["borrowed"]} for r in rows}


def get_events(conn: sqlite3.Connection, order_id: str) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, version, kind, payload, created_at FROM ledger_events "
        "WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "version": r["version"],
            "kind": r["kind"],
            "payload": json.loads(r["payload"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def bump_version(conn: sqlite3.Connection, order_id: str, now: str) -> int:
    conn.execute(
        "UPDATE orders SET version = version + 1, updated_at = ? WHERE order_id = ?",
        (now, order_id),
    )
    row = conn.execute(
        "SELECT version FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    return int(row["version"])


def add_event(
    conn: sqlite3.Connection, order_id: str, version: int, kind: str,
    payload: Dict[str, Any], now: str,
) -> None:
    conn.execute(
        "INSERT INTO ledger_events(order_id, version, kind, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (order_id, version, kind, json.dumps(payload, ensure_ascii=False), now),
    )


def upsert_piece(
    conn: sqlite3.Connection, order_id: str, type_id: str,
    loose_delta: int, borrowed_delta: int,
) -> None:
    conn.execute(
        """
        INSERT INTO ledger_pieces(order_id, type_id, loose, borrowed)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(order_id, type_id) DO UPDATE SET
            loose = ledger_pieces.loose + excluded.loose,
            borrowed = ledger_pieces.borrowed + excluded.borrowed
        """,
        (order_id, type_id, loose_delta, borrowed_delta),
    )


def snapshot(conn: sqlite3.Connection, order_id: str) -> Tuple[int, Dict[str, int], List[sqlite3.Row]]:
    """同一快照内取版本、散字、行状态（核算一致性要求）。"""
    row = get_order_row(conn, order_id)
    if row is None:
        raise KeyError(order_id)
    version = int(row["version"])
    ledger = get_ledger(conn, order_id)
    loose = {t: v["loose"] for t, v in ledger.items()}
    lines = get_lines(conn, order_id)
    return version, loose, lines
