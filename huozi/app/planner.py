"""借字核算与改行顺序优化（纯函数，不依赖 Web/数据库）。

业务规则
--------
排字盘一次只容一行：待改行逐行处理，每行只拆排一次。处理某行时，
先把原排整行拆回散字，再用「当前散字 + 本行拆回字」排改稿；
某类字粒不够才借，借到的字入散字台账并可在后续各行周转。

对一个固定的改行顺序，过程完全确定；不同顺序会造成不同的临时缺口，
因此最少预借总量 = 在所有改行排列中取最优。本模块先用贪心求上界，
再用带「支配剪枝备忘录」的精确 DFS 求全局最优（待改行 ≤ 10）。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Sequence, Tuple


# ---------- 基础工具 ----------

def counts(seq: Sequence[str]) -> Counter:
    """字粒编号序列 -> 各类计数。"""
    return Counter(seq)


def is_changed(original: Sequence[str], revised: Sequence[str]) -> bool:
    """未改文的行（序列完全相同）不动，其余为待改行。"""
    return list(original) != list(revised)


def _universe(loose: Mapping[str, int], lines: Sequence[Tuple[Counter, Counter]]) -> List[str]:
    types = set(loose.keys())
    for c, r in lines:
        types.update(c.keys())
        types.update(r.keys())
    return sorted(types)


# ---------- 单顺序模拟 ----------

@dataclass
class Step:
    """处理一行后的台账变化。"""

    line_index: int
    borrow: Dict[str, int]          # 本行新借各类字粒（只含有借出的类）
    borrow_total: int               # 本行新借总数
    borrowed_after: Dict[str, int]  # 处理完本行后累计已借
    loose_after: Dict[str, int]     # 处理完本行后散字台账


@dataclass
class Simulation:
    order: List[int]
    borrow_total: int
    final_borrow: Dict[str, int]
    final_loose: Dict[str, int]
    steps: List[Step] = field(default_factory=list)


def simulate(
    loose: Mapping[str, int],
    lines: Sequence[Tuple[Counter, Counter]],
    order: Sequence[int],
    *,
    collect_steps: bool = False,
) -> Simulation:
    """按给定改行顺序模拟整个拆排过程。

    每行：先把原排 c 拆回（散字 += c），再排改稿 r，缺口才借。
    借字入散字并参与后续周转。
    """
    stock: Dict[str, int] = {k: int(v) for k, v in loose.items()}
    borrowed: Dict[str, int] = {}
    total = 0
    steps: List[Step] = []

    for idx in order:
        c, r = lines[idx]
        # 1) 本行原排整行拆回散字
        for t, n in c.items():
            stock[t] = stock.get(t, 0) + n
        # 2) 排改稿，逐类核对，不够才借
        line_borrow: Dict[str, int] = {}
        for t, need in r.items():
            have = stock.get(t, 0)
            if need > have:
                gap = need - have
                line_borrow[t] = gap
                # 借 gap 粒补足后整类排用 need 粒，库存恰好归零
                stock[t] = have + gap - need
                borrowed[t] = borrowed.get(t, 0) + gap
                total += gap
            else:
                stock[t] = have - need
        if collect_steps:
            steps.append(
                Step(
                    line_index=idx,
                    borrow=dict(line_borrow),
                    borrow_total=sum(line_borrow.values()),
                    borrowed_after=dict(borrowed),
                    loose_after=dict(stock),
                )
            )

    return Simulation(
        order=list(order),
        borrow_total=total,
        final_borrow=dict(borrowed),
        final_loose=stock,
        steps=steps,
    )


# ---------- 精确优化 ----------

def _greedy_order(
    lines: Sequence[Tuple[Counter, Counter]],
    key,
) -> List[int]:
    """静态贪心：按 key 给出的分值逐行挑选。"""
    idxs = list(range(len(lines)))
    idxs.sort(key=lambda i: key(lines[i]))
    return idxs


def solve(loose: Mapping[str, int], lines: Sequence[Tuple[Counter, Counter]]) -> Simulation:
    """求最少预借字粒总数及对应改行顺序（含逐步明细）。

    lines 只包含待改行（未改文的行已在外层剔除）。
    返回的 Simulation 带每一步借量与台账快照。
    """
    n = len(lines)
    if n == 0:
        return simulate(loose, lines, [], collect_steps=True)

    types = _universe(loose, lines)
    pos = {t: i for i, t in enumerate(types)}
    init_stock = [loose.get(t, 0) for t in types]

    # --- 贪心初解（多个启发式取上界）---
    seeds: List[List[int]] = []
    # 1) 净需求小的行先做（先拆回、少占用）
    seeds.append(_greedy_order(lines, lambda cr: sum((cr[1] - cr[0]).values())))
    # 2) 拆回量大的行先做（先补血）
    seeds.append(_greedy_order(lines, lambda cr: -sum(cr[0].values())))
    # 3) 改稿用量小的行先做（缺口小的先行）
    seeds.append(_greedy_order(lines, lambda cr: sum(cr[1].values())))
    # 4) 动态贪心：每一步选「立刻新增借量最少」的行，平分取净需求小者
    dyn_order: List[int] = []
    stock = {k: int(v) for k, v in loose.items()}
    left = set(range(n))
    while left:
        best_i, best_gap, best_net = None, None, None
        for i in left:
            c, r = lines[i]
            gap = 0
            for t, need in r.items():
                have = stock.get(t, 0) + c.get(t, 0)
                if need > have:
                    gap += need - have
            net = sum((r - c).values())
            if (
                best_i is None
                or gap < best_gap
                or (gap == best_gap and net < best_net)
            ):
                best_i, best_gap, best_net = i, gap, net
        dyn_order.append(best_i)
        c, r = lines[best_i]
        for t, nn in c.items():
            stock[t] = stock.get(t, 0) + nn
        for t, need in r.items():
            stock[t] = stock.get(t, 0) - need
        left.remove(best_i)
    seeds.append(dyn_order)

    best = min((simulate(loose, lines, s) for s in seeds), key=lambda s: s.borrow_total)

    # --- 精确 DFS：节点直接携带「当前散字 stock + 累计借量 b_vec」，
    # 与 simulate 同构地逐行递推，避免掩码库存代数出错。
    # 剪枝：同掩码下，若已有状态的借量向量逐分量 <= 新向量，则新状态
    # 被支配（其库存也逐分量 <=，未来可行空间是子集），可安全丢弃。
    full = (1 << n) - 1
    frontier: Dict[int, List[Tuple[int, ...]]] = {0: [tuple(0 for _ in types)]}
    best_value = best.borrow_total
    best_order: List[int] = list(best.order)
    init_vec = tuple(init_stock)

    def dfs(
        mask: int,
        stock_vec: Tuple[int, ...],
        b_vec: Tuple[int, ...],
        b_total: int,
        path: List[int],
    ) -> None:
        nonlocal best_value, best_order
        if mask == full:
            if b_total < best_value:
                best_value = b_total
                best_order = list(path)
            return
        if b_total >= best_value:
            return

        for i in range(n):
            bit = 1 << i
            if mask & bit:
                continue
            c, r = lines[i]
            new_stock = list(stock_vec)
            new_b = list(b_vec)
            added = 0
            # 1) 本行原排整行拆回散字
            for t, nn in c.items():
                new_stock[pos[t]] += nn
            # 2) 排改稿，逐类核对，不够才借（借 gap 补足后整类排用 need）
            for t, need in r.items():
                j = pos[t]
                have = new_stock[j]
                if need > have:
                    gap = need - have
                    new_b[j] += gap
                    added += gap
                    new_stock[j] = have + gap - need  # 缺口补满后排用，归零
                else:
                    new_stock[j] = have - need
            new_total = b_total + added
            if new_total >= best_value:
                continue
            new_mask = mask | bit
            new_b_tuple = tuple(new_b)
            # 支配剪枝：旧向量逐分量 <= 新向量 -> 新状态必不会更优
            if any(
                all(o <= nv for o, nv in zip(old, new_b_tuple))
                for old in frontier.get(new_mask, [])
            ):
                continue
            frontier[new_mask] = [
                old
                for old in frontier.get(new_mask, [])
                if not all(nv <= o for o, nv in zip(old, new_b_tuple))
            ]
            frontier[new_mask].append(new_b_tuple)
            path.append(i)
            dfs(new_mask, tuple(new_stock), new_b_tuple, new_total, path)
            path.pop()

    dfs(0, init_vec, tuple(0 for _ in types), 0, [])
    return simulate(loose, lines, best_order, collect_steps=True)


# ---------- 暴力枚举（仅供测试交叉验证）----------

def brute_force(loose: Mapping[str, int], lines: Sequence[Tuple[Counter, Counter]]) -> Simulation:
    import itertools

    if not lines:
        return simulate(loose, lines, [], collect_steps=True)
    return min(
        (simulate(loose, lines, p) for p in itertools.permutations(range(len(lines)))),
        key=lambda s: s.borrow_total,
    )
