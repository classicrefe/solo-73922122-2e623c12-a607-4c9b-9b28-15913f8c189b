"""业务编排：开单 / 记实借 / 报工核对 / 最少借字核算。"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import db
from .planner import counts, is_changed, solve
from .schemas import OrderCreate


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex[:16]


# ---------- 序列化 ----------

def order_to_dict(conn, order_id: str) -> Dict[str, Any]:
    # 版本、行状态、散字须来自同一快照；用自己的只读事务保证回执/查询
    # 里整本账与标注的版本对得上。WAL 下读事务不阻塞别的单登记实借。
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN")
    try:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise KeyError(order_id)
        ledger = db.get_ledger(conn, order_id)
        lines = []
        for lr in db.get_lines(conn, order_id):
            lines.append(
                {
                    "index": lr["line_index"],
                    "original": _loads(lr["original"]),
                    "revised": _loads(lr["revised"]),
                    "changed": bool(lr["changed"]),
                    "status": lr["status"],
                    "completed_at": lr["completed_at"],
                }
            )
        return {
            "order_id": row["order_id"],
            "title": row["title"],
            "version": row["version"],
            "lines": lines,
            "loose": {t: v["loose"] for t, v in sorted(ledger.items())},
            "borrowed_total": {
                t: v["borrowed"] for t, v in sorted(ledger.items()) if v["borrowed"] > 0
            },
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    finally:
        if own_tx and conn.in_transaction:
            conn.execute("ROLLBACK")


def _loads(s: str) -> List[str]:
    import json

    return json.loads(s)


# ---------- 开单 ----------

def create_order(conn, payload: OrderCreate) -> Dict[str, Any]:
    order_id = _new_id()
    now = _now()
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO orders(order_id, title, version, created_at, updated_at) "
            "VALUES (?, ?, 1, ?, ?)",
            (order_id, payload.title, now, now),
        )
        import json

        for i, line in enumerate(payload.lines):
            changed = is_changed(line.original, line.revised)
            conn.execute(
                "INSERT INTO order_lines(order_id, line_index, original, revised, "
                "changed, status) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    i,
                    json.dumps(line.original, ensure_ascii=False),
                    json.dumps(line.revised, ensure_ascii=False),
                    1 if changed else 0,
                    "pending" if changed else "untouched",
                ),
            )
        for t, n in payload.loose.items():
            # 零数也登记，保持台账类型完整
            conn.execute(
                "INSERT INTO ledger_pieces(order_id, type_id, loose, borrowed) "
                "VALUES (?, ?, ?, 0)",
                (order_id, t, n),
            )
        db.add_event(
            conn,
            order_id,
            1,
            "create",
            {
                "title": payload.title,
                "lines": len(payload.lines),
                "loose": payload.loose,
            },
            now,
        )
    return order_to_dict(conn, order_id)


# ---------- 记实借 ----------

def register_borrow(conn, order_id: str, pieces: Dict[str, int]) -> Dict[str, Any]:
    with db.write_tx(conn):
        if db.get_order_row(conn, order_id) is None:
            raise KeyError(order_id)
        now = _now()
        for t, n in pieces.items():
            # 借字入散字台账：散字 +n，累计实借 +n
            db.upsert_piece(conn, order_id, t, loose_delta=n, borrowed_delta=n)
        version = db.bump_version(conn, order_id, now)
        db.add_event(conn, order_id, version, "borrow", {"pieces": pieces}, now)
        result = {
            "order_id": order_id,
            "version": version,
            "added": dict(pieces),
            "added_total": sum(pieces.values()),
        }
    full = order_to_dict(conn, order_id)
    result["loose"] = full["loose"]
    result["borrowed_total"] = full["borrowed_total"]
    return result


# ---------- 报工 ----------

class Reject(Exception):
    """业务拒收：不改账。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def report_done(
    conn, order_id: str, line_index: int, expected_version: Optional[int]
) -> Dict[str, Any]:
    # 核对与落账必须在同一把写锁内完成：若先只读核对、再另开写事务，
    # 两行并发报工都会看到同一份散字而各自通过，把最后一粒字扣成负数。
    # 版本不符、缺字、行不符等拒收一律只留流水，不改散字/状态/版本。
    result: Optional[Dict[str, Any]] = None
    rejection: Optional[Reject] = None
    with db.write_tx(conn):
        now = _now()
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise KeyError(order_id)
        version = int(row["version"])
        if expected_version is not None and expected_version != version:
            raise Reject(
                "version_conflict",
                f"台账版本已变化：期望 {expected_version}，当前 {version}",
            )
        lines = {r["line_index"]: r for r in db.get_lines(conn, order_id)}
        if line_index not in lines:
            raise Reject("line_not_found", f"行号 {line_index} 不存在")
        lr = lines[line_index]

        # 未改文的行不动：不纳入拆排，拒收且不改账
        if lr["status"] == "untouched":
            raise Reject("line_untouched", f"第 {line_index} 行未改文，不动行，无需报工")

        # 重复报完同一行：幂等，不再增减字数，版本与字数照旧
        if lr["status"] == "done":
            result = {
                "order_id": order_id,
                "version": version,
                "line_index": line_index,
                "status": "done",
                "already_done": True,
                "consumed": {},
                "returned": {},
                "loose": order_to_dict(conn, order_id)["loose"],
            }
        else:
            original: List[str] = _loads(lr["original"])
            revised: List[str] = _loads(lr["revised"])
            need = counts(revised)          # 排整行所需各类字粒
            returned = counts(original)     # 本行拆回

            ledger = db.get_ledger(conn, order_id)
            # 核对：入账时散字（含已记实借）+ 本行拆回，须够排整行
            shortages: Dict[str, int] = {}
            for t, n in need.items():
                available = ledger.get(t, {}).get("loose", 0) + returned.get(t, 0)
                if available < n:
                    shortages[t] = n - available

            if shortages:
                # 拒收不改账：流水记下当时判断所据的版本；先提交流水再抛
                db.add_event(
                    conn,
                    order_id,
                    version,
                    "report_reject",
                    {"line_index": line_index, "shortages": shortages},
                    now,
                )
                rejection = Reject(
                    "insufficient_pieces",
                    f"散字加本行拆回仍不足，缺口 {shortages}；拒收，台账未改动",
                )
            else:
                # 核对通过：先拆回再扣改稿，散字、行状态、版本、完工流水一起提交
                for t, n in returned.items():
                    db.upsert_piece(conn, order_id, t, loose_delta=n, borrowed_delta=0)
                for t, n in need.items():
                    db.upsert_piece(conn, order_id, t, loose_delta=-n, borrowed_delta=0)
                conn.execute(
                    "UPDATE order_lines SET status = 'done', completed_at = ? "
                    "WHERE order_id = ? AND line_index = ?",
                    (now, order_id, line_index),
                )
                new_version = db.bump_version(conn, order_id, now)
                db.add_event(
                    conn,
                    order_id,
                    new_version,
                    "report_done",
                    {
                        "line_index": line_index,
                        "returned": dict(returned),
                        "consumed": dict(need),
                    },
                    now,
                )
                result = {
                    "order_id": order_id,
                    "version": new_version,
                    "line_index": line_index,
                    "status": "done",
                    "already_done": False,
                    "consumed": dict(need),
                    "returned": dict(returned),
                    "loose": {
                        t: v["loose"]
                        for t, v in sorted(db.get_ledger(conn, order_id).items())
                    },
                }
    if rejection is not None:
        raise rejection
    assert result is not None
    return result


# ---------- 核算 ----------

def make_plan(conn, order_id: str) -> Dict[str, Any]:
    """同一台账版本内取散字与待改行，求最少预借及改行顺序。"""
    conn.execute("BEGIN")
    try:
        version, loose, line_rows = db.snapshot(conn, order_id)
        pending: List[Tuple[Counter, Counter]] = []
        pending_indices: List[int] = []
        import json

        for lr in line_rows:
            if lr["status"] == "pending":
                pending_indices.append(lr["line_index"])
                pending.append(
                    (
                        counts(json.loads(lr["original"])),
                        counts(json.loads(lr["revised"])),
                    )
                )
        sim = solve(loose, pending)
        # solve 返回的 order 是 pending 列表中的位置，映射回真实行号
        real_order = [pending_indices[i] for i in sim.order]
        steps = []
        for seq, st in enumerate(sim.steps, start=1):
            steps.append(
                {
                    "seq": seq,
                    "line_index": pending_indices[st.line_index],
                    "borrow": dict(sorted(st.borrow.items())),
                    "borrow_total": st.borrow_total,
                    "borrowed_after": dict(sorted(st.borrowed_after.items())),
                    "loose_after": dict(sorted(st.loose_after.items())),
                }
            )
        return {
            "order_id": order_id,
            "version": version,
            "pending_line_indices": pending_indices,
            "order": real_order,
            "borrow_total": sim.borrow_total,
            "borrow_by_type": dict(sorted(sim.final_borrow.items())),
            "final_loose": dict(sorted(sim.final_loose.items())),
            "steps": steps,
        }
    finally:
        conn.execute("ROLLBACK")  # 纯读，结束快照
