"""API 关键自测：开单/核算/记实借/报工/拒收/幂等/版本一致性。"""

import os

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _make(lines, loose=None, title=None):
    payload = {"lines": lines, "loose": loose or {}}
    if title:
        payload["title"] = title
    r = client.post("/orders", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


# ---------- 校验 ----------

def test_validation_limits():
    # 11 行拒收
    r = client.post(
        "/orders",
        json={"lines": [{"original": [], "revised": []} for _ in range(11)], "loose": {}},
    )
    assert r.status_code == 422
    # 单行 31 粒拒收
    r = client.post(
        "/orders",
        json={
            "lines": [{"original": ["a"] * 31, "revised": []}],
            "loose": {},
        },
    )
    assert r.status_code == 422
    # 负数散字拒收
    r = client.post(
        "/orders",
        json={"lines": [{"original": [], "revised": ["a"]}], "loose": {"a": -1}},
    )
    assert r.status_code == 422
    # 空单拒收
    r = client.post("/orders", json={"lines": [], "loose": {}})
    assert r.status_code == 422


def test_untouched_line_status():
    o = _make(
        [
            {"original": ["x", "y"], "revised": ["x", "y"]},  # 未改文
            {"original": ["x"], "revised": ["y"]},             # 待改
        ],
        loose={"x": 0, "y": 1},
    )
    assert o["lines"][0]["status"] == "untouched"
    assert o["lines"][1]["status"] == "pending"
    # 未改文行报工被拒收且不改账
    r = client.post(f"/orders/{o['order_id']}/report", json={"line_index": 0})
    assert r.status_code == 422
    assert r.json()["code"] == "line_untouched"
    again = client.get(f"/orders/{o['order_id']}").json()
    assert again["version"] == 1


# ---------- 核算与顺序 ----------

def test_plan_chooses_best_order_and_labels_version():
    # 三行循环 a->b, b->c, c->a，无散字：顺序得当时借 1 粒即可周转。
    o = _make(
        [
            {"original": ["a"], "revised": ["b"]},
            {"original": ["b"], "revised": ["c"]},
            {"original": ["c"], "revised": ["a"]},
        ]
    )
    r = client.get(f"/orders/{o['order_id']}/plan")
    assert r.status_code == 200
    plan = r.json()
    assert plan["version"] == 1
    assert plan["borrow_total"] == 1
    # 首行借 1 粒，后续行靠本行拆回周转、零新借
    assert plan["steps"][0]["borrow_total"] == 1
    assert all(s["borrow_total"] == 0 for s in plan["steps"][1:])
    assert sum(plan["borrow_by_type"].values()) == 1


# ---------- 记实借 + 报工全流程 ----------

def test_borrow_report_full_flow():
    o = _make(
        [
            {"original": ["a"], "revised": ["b"]},
            {"original": ["b"], "revised": ["a", "a"]},
        ]
    )
    oid = o["order_id"]

    # 无散字直接报 L0：拆回 1 a，改稿需 1 b，缺 b -> 拒收不改账
    r = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "insufficient_pieces"
    assert body["detail"].find("'b': 1") >= 0
    unchanged = client.get(f"/orders/{oid}").json()
    assert unchanged["version"] == 1
    assert unchanged["lines"][0]["status"] == "pending"
    # 拒收事件留痕，但不改版本
    ev = client.get(f"/orders/{oid}/events").json()["events"]
    assert ev[-1]["kind"] == "report_reject"

    # 师傅登记实借 1 个 b：入散字，版本 +1
    r = client.post(f"/orders/{oid}/borrow", json={"pieces": {"b": 1}})
    assert r.status_code == 200
    assert r.json()["version"] == 2
    assert r.json()["loose"]["b"] == 1
    assert r.json()["borrowed_total"] == {"b": 1}

    # 再报 L0：散字 b1 + 拆回 a1，够排 b1，通过
    r = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r.status_code == 200
    rep = r.json()
    assert rep["already_done"] is False
    assert rep["version"] == 3
    assert rep["loose"] == {"a": 1, "b": 0}  # 拆回 a，b 用尽

    # 重复报同一行：幂等，版本/字数不变
    r = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r.status_code == 200
    rep2 = r.json()
    assert rep2["already_done"] is True
    assert rep2["version"] == 3
    assert rep2["loose"] == {"a": 1, "b": 0}

    # 报 L1：拆回 b1，散字 a1 -> 可用 a1 b1，改稿需 aa，缺 1 a，拒收
    r = client.post(f"/orders/{oid}/report", json={"line_index": 1})
    assert r.status_code == 422
    assert r.json()["code"] == "insufficient_pieces"

    # 再借 1 a 后报 L1 通过
    client.post(f"/orders/{oid}/borrow", json={"pieces": {"a": 1}})
    r = client.post(f"/orders/{oid}/report", json={"line_index": 1})
    assert r.status_code == 200
    assert r.json()["status"] == "done"
    # 终态：初始 0 + 借 b1 a1 + 拆回(a1+b1) - 排用(b1+aa1+b1)= a:0+1+1-2=0,
    # b: 1+0+1-1=1
    final = client.get(f"/orders/{oid}").json()
    assert final["loose"] == {"a": 0, "b": 1}
    assert final["borrowed_total"] == {"a": 1, "b": 1}

    # 无待改行后核算：零借、空顺序，版本标注当前台账版本
    plan = client.get(f"/orders/{oid}/plan").json()
    assert plan["borrow_total"] == 0
    assert plan["order"] == []
    assert plan["pending_line_indices"] == []
    assert plan["version"] == final["version"]


def test_plan_tracks_ledger_after_borrow_and_report():
    o = _make([{"original": ["a"], "revised": ["b"]}])
    oid = o["order_id"]
    plan0 = client.get(f"/orders/{oid}/plan").json()
    assert plan0["borrow_total"] == 1
    assert plan0["borrow_by_type"] == {"b": 1}

    client.post(f"/orders/{oid}/borrow", json={"pieces": {"b": 1}})
    plan1 = client.get(f"/orders/{oid}/plan").json()
    assert plan1["version"] == 2
    assert plan1["borrow_total"] == 0  # 已实借补足，剩余无需再借

    client.post(f"/orders/{oid}/report", json={"line_index": 0})
    plan2 = client.get(f"/orders/{oid}/plan").json()
    assert plan2["pending_line_indices"] == []


def test_optimistic_version_conflict():
    o = _make([{"original": ["a"], "revised": ["b"]}], loose={"b": 1})
    oid = o["order_id"]
    # 先借一笔把版本推到 2，再带着旧版本号报工 -> 409 且不改账
    client.post(f"/orders/{oid}/borrow", json={"pieces": {"z": 1}})
    r = client.post(
        f"/orders/{oid}/report",
        json={"line_index": 0, "expected_version": 1},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "version_conflict"
    cur = client.get(f"/orders/{oid}").json()
    assert cur["lines"][0]["status"] == "pending"
    # 带当前版本号则通过
    r = client.post(
        f"/orders/{oid}/report",
        json={"line_index": 0, "expected_version": 2},
    )
    assert r.status_code == 200


def test_borrow_validation_and_unknown_order():
    r = client.post("/orders/nope/borrow", json={"pieces": {"a": 1}})
    assert r.status_code == 404
    o = _make([{"original": [], "revised": ["a"]}])
    # 零或负数借量拒收
    r = client.post(f"/orders/{o['order_id']}/borrow", json={"pieces": {"a": 0}})
    assert r.status_code == 422
    r = client.post(f"/orders/{o['order_id']}/report", json={"line_index": 99})
    assert r.status_code == 404


def test_reused_type_borrow_turnover():
    # 同一类字粒周转：L0 c->d，L1 e->c，无散字。
    # 先做 L0：借 1 粒 d，拆回的 c 留在散字；再做 L1 时用该 c 周转，零新借。
    o = _make(
        [
            {"original": ["c"], "revised": ["d"]},
            {"original": ["e"], "revised": ["c"]},
        ],
        loose={},
    )
    oid = o["order_id"]
    plan = client.get(f"/orders/{oid}/plan").json()
    assert plan["order"] == [0, 1]
    assert plan["borrow_total"] == 1
    assert plan["borrow_by_type"] == {"d": 1}
    assert plan["steps"][0]["line_index"] == 0
    assert plan["steps"][1]["borrow_total"] == 0  # 拆回字周转，无需再借


# ---------- 并发争最后一粒散字 ----------

def test_concurrent_reports_cannot_double_spend_last_piece():
    """两行同时报工，只共享最后一粒散字：恰一行通过。

    修复前「只读核对 + 另开写事务」会让两行都看到同一粒字而都通过，
    散字被扣成负数，两行都变 done，核算里再也找不到本该待改的行。
    """
    import tempfile
    import threading

    from app import db, service
    from app.schemas import LineIn, OrderCreate

    # 用独立库与独立连接，模拟两个并发请求（TestClient 共用进程亦可，但
    # 这里直接走连接层，线程真正并发）。
    path = tempfile.NamedTemporaryFile(prefix="huozi-race-", suffix=".db", delete=False)
    path.close()
    db.init_db(path.name)
    try:
        with db.get_conn(path.name) as c:
            order = service.create_order(
                c,
                OrderCreate(
                    lines=[
                        LineIn(original=["a"], revised=["x"]),
                        LineIn(original=["a"], revised=["x"]),
                    ],
                    loose={"x": 1},
                ),
            )
        oid = order["order_id"]
        barrier = threading.Barrier(2)
        outcomes = {}

        def worker(i):
            barrier.wait()
            with db.get_conn(path.name) as c:
                try:
                    outcomes[i] = service.report_done(c, oid, i, None)
                except service.Reject as exc:
                    outcomes[i] = exc.code

        ts = [threading.Thread(target=worker, args=(i,)) for i in (0, 1)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

        with db.get_conn(path.name) as c:
            state = service.order_to_dict(c, oid)
            plan = service.make_plan(c, oid)
        oks = [i for i, v in outcomes.items() if isinstance(v, dict)]
        rejects = [i for i, v in outcomes.items() if v == "insufficient_pieces"]
        assert len(oks) == 1 and len(rejects) == 1, outcomes
        assert all(n >= 0 for n in state["loose"].values()), state["loose"]
        assert state["loose"]["x"] == 0
        statuses = [l["status"] for l in state["lines"]]
        assert sorted(statuses) == ["done", "pending"]  # 另一行仍待改
        # 核算仍能找到本该待改的那一行
        assert plan["pending_line_indices"] == [rejects[0]]
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(path.name + suffix)
            except OSError:
                pass


def test_ledger_read_does_not_block_other_order_borrow():
    """读整本散字账/核算不阻塞别的单登记实借（WAL 只读快照）。"""
    import tempfile
    import threading
    import time

    from app import db, service
    from app.schemas import LineIn, OrderCreate

    path = tempfile.NamedTemporaryFile(prefix="huozi-rw-", suffix=".db", delete=False)
    path.close()
    db.init_db(path.name)
    try:
        with db.get_conn(path.name) as c:
            a = service.create_order(
                c, OrderCreate(lines=[LineIn(original=[], revised=["x"])], loose={})
            )
            b = service.create_order(
                c, OrderCreate(lines=[LineIn(original=[], revised=["y"])], loose={})
            )
        read_started = threading.Event()
        seen = {}

        def reader():
            conn = db._connect(path.name)
            conn.execute("BEGIN")
            try:
                seen["snapshot"] = db.snapshot(conn, a["order_id"])[:2]
                read_started.set()
                time.sleep(0.3)  # 持有读快照
            finally:
                conn.execute("ROLLBACK")
                conn.close()

        def writer():
            read_started.wait()
            t0 = time.perf_counter()
            with db.get_conn(path.name) as c:
                service.register_borrow(c, b["order_id"], {"y": 1})
            seen["write_seconds"] = time.perf_counter() - t0

        tr = threading.Thread(target=reader)
        tw = threading.Thread(target=writer)
        tw.start()
        tr.start()
        tr.join()
        tw.join()
        # 读快照看到了 A 的旧版本与空账；B 的借字不被读事务挡住
        assert seen["snapshot"] == (1, {})
        assert seen["write_seconds"] < 0.3, seen["write_seconds"]
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(path.name + suffix)
            except OSError:
                pass


def test_split_return_feeds_next_line():
    """先拆回的字可供下一行用：L0 a->b 拆回 a，L1 c->a 用这粒 a，零新借。"""
    o = _make(
        [
            {"original": ["a"], "revised": ["b"]},
            {"original": ["c"], "revised": ["a"]},
        ]
    )
    oid = o["order_id"]
    client.post(f"/orders/{oid}/borrow", json={"pieces": {"b": 1}})
    r0 = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r0.status_code == 200
    assert r0.json()["loose"] == {"a": 1, "b": 0}
    # L1 需 a 1：直接吃 L0 拆回的 a，无需再借
    r1 = client.post(f"/orders/{oid}/report", json={"line_index": 1})
    assert r1.status_code == 200
    assert r1.json()["consumed"] == {"a": 1}
    assert r1.json()["returned"] == {"c": 1}
    assert r1.json()["loose"] == {"a": 0, "b": 0, "c": 1}


def test_done_report_expected_version_semantics():
    """已完工行重报：版本相符或未带版本都按原格式幂等返回；版本不符仍 409。"""
    o = _make(
        [
            {"original": ["a"], "revised": ["b"]},
            {"original": ["c"], "revised": ["d"]},
        ],
        loose={"b": 1, "d": 1},
    )
    oid = o["order_id"]
    r = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r.status_code == 200
    done_version = r.json()["version"]
    assert done_version == 2

    # 未带版本：原格式、字数与版本照旧
    r = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r.status_code == 200
    body = r.json()
    assert body["already_done"] is True and body["version"] == done_version
    assert body["consumed"] == {} and body["returned"] == {}
    assert body["loose"] == {"a": 1, "b": 0, "d": 1}

    # 版本相符：同样幂等
    r = client.post(
        f"/orders/{oid}/report",
        json={"line_index": 0, "expected_version": done_version},
    )
    assert r.status_code == 200
    assert r.json()["already_done"] is True
    assert r.json()["version"] == done_version

    # 别行报工把版本推进后再带旧版本重报：409，且不改账
    r = client.post(f"/orders/{oid}/report", json={"line_index": 1})
    assert r.status_code == 200 and r.json()["version"] == 3
    r = client.post(
        f"/orders/{oid}/report",
        json={"line_index": 0, "expected_version": done_version},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "version_conflict"
    assert client.get(f"/orders/{oid}").json()["version"] == 3


def test_reject_event_records_judging_version_and_plan_same_snapshot():
    """拒收流水记判断所据版本；核算按同一版散字与待改行出结果。"""
    o = _make([{"original": ["a"], "revised": ["b"]}], loose={})
    oid = o["order_id"]
    r = client.post(f"/orders/{oid}/report", json={"line_index": 0})
    assert r.status_code == 422
    events = client.get(f"/orders/{oid}/events").json()["events"]
    reject = events[-1]
    assert reject["kind"] == "report_reject"
    assert reject["version"] == 1  # 当时判断所据版本，不是改动后的版本
    assert reject["payload"]["shortages"] == {"b": 1}
    # 拒收不改账：版本、散字、行状态都不变；核算仍按版本 1 看到该待改行
    state = client.get(f"/orders/{oid}").json()
    assert state["version"] == 1
    assert state["loose"] == {}
    assert state["lines"][0]["status"] == "pending"
    plan = client.get(f"/orders/{oid}/plan").json()
    assert plan["version"] == 1
    assert plan["pending_line_indices"] == [0]
    assert plan["borrow_by_type"] == {"b": 1}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
