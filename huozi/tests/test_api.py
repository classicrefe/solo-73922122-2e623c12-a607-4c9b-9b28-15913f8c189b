"""API 关键自测：开单/核算/记实借/报工/拒收/幂等/版本一致性。"""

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


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
