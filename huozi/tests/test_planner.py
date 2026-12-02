"""算法层关键自测：模拟核算、顺序优化、与暴力枚举交叉验证。"""

import random

import pytest

from app.planner import brute_force, counts, is_changed, simulate, solve


def test_counts_and_changed():
    assert counts(["a", "a", "b"]) == {"a": 2, "b": 1}
    assert is_changed(["a", "b"], ["a", "b"]) is False
    assert is_changed(["a", "b"], ["b", "a"]) is True  # 排序不同也算改
    assert is_changed([], []) is False


def test_no_lines_no_borrow():
    sim = solve({"a": 3}, [])
    assert sim.borrow_total == 0
    assert sim.order == []
    assert sim.final_loose == {"a": 3}


def test_loose_sufficient_no_borrow():
    lines = [(counts(["a"]), counts(["b"])), (counts(["b"]), counts(["a"]))]
    sim = solve({"a": 1, "b": 1}, lines)
    assert sim.borrow_total == 0
    # 两种顺序都可行，逐步台账守恒
    assert sum(sim.final_loose.values()) == 2


def test_order_matters_example():
    # 三行循环：L0 a->b，L1 b->c，L2 c->a，无散字。
    # 每行拆回的字恰好是另一行的改稿所需；顺序得当时借 1 粒即可周转，
    # 最差顺序要借 3 粒。最优总量 1。
    lines = [
        (counts(["a"]), counts(["b"])),
        (counts(["b"]), counts(["c"])),
        (counts(["c"]), counts(["a"])),
    ]
    sim = solve({}, lines)
    assert sim.borrow_total == 1
    # 最优顺序逐步验证：第一行借 1 粒，之后全部靠拆回周转
    assert sim.steps[0].borrow_total == 1
    assert all(st.borrow_total == 0 for st in sim.steps[1:])
    # 反向核对：任一排列的借量都不少于最优
    assert all(
        simulate({}, lines, p).borrow_total >= 1 for p in [(0, 1, 2), (0, 2, 1)]
    )


def test_steps_match_simulation():
    lines = [
        (counts(["a", "a"]), counts(["b"])),
        (counts(["b", "c"]), counts(["a", "c", "c"])),
    ]
    sim = solve({"c": 1}, lines)
    again = simulate({"c": 1}, lines, sim.order, collect_steps=True)
    assert again.borrow_total == sim.borrow_total
    assert [s.line_index for s in again.steps] == [s.line_index for s in sim.steps]
    assert [s.borrow for s in again.steps] == [s.borrow for s in sim.steps]
    # 守恒恒等式（按类）：
    # stock_final = stock_init + 拆回总量 - 排用总量 + 累计借量。
    # 借字入散字台账、未排用的部分留在库中，故借量要加回。
    init_loose = {"c": 1}
    all_types = set(sim.final_loose) | set(init_loose) | set(sim.final_borrow)
    for t in all_types:
        lhs = sim.final_loose.get(t, 0)
        rhs = (
            init_loose.get(t, 0)
            + sum(c.get(t, 0) for c, _ in lines)
            - sum(r.get(t, 0) for _, r in lines)
            + sim.final_borrow.get(t, 0)
        )
        assert lhs == rhs


def test_solve_matches_brute_force_random():
    rng = random.Random(20261202)
    for trial in range(60):
        n = rng.randint(1, 5)
        alphabet = [chr(ord("a") + k) for k in range(rng.randint(1, 5))]
        loose = {t: rng.randint(0, 2) for t in alphabet}
        lines = []
        for _ in range(n):
            c = [rng.choice(alphabet) for _ in range(rng.randint(0, 4))]
            r = [rng.choice(alphabet) for _ in range(rng.randint(0, 4))]
            lines.append((counts(c), counts(r)))
        opt = solve(loose, lines)
        bf = brute_force(loose, lines)
        assert opt.borrow_total == bf.borrow_total, (trial, loose, lines)
        # solve 给的顺序本身可复现该最优值
        assert simulate(loose, lines, opt.order).borrow_total == bf.borrow_total


def test_max_ten_lines_performance():
    # 10 待改行、多类字粒，精确解须在合理时间内返回
    rng = random.Random(7)
    alphabet = [f"t{k}" for k in range(12)]
    loose = {t: rng.randint(0, 3) for t in alphabet}
    lines = []
    for _ in range(10):
        c = [rng.choice(alphabet) for _ in range(rng.randint(1, 6))]
        r = [rng.choice(alphabet) for _ in range(rng.randint(1, 6))]
        lines.append((counts(c), counts(r)))
    import time

    t0 = time.perf_counter()
    sim = solve(loose, lines)
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0
    # 与贪心/任意顺序相比不更差
    assert sim.borrow_total <= simulate(loose, lines, list(range(10))).borrow_total


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
