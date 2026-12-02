# 活字印坊借字核算服务

排字盘一次只容一行：待改行逐行拆排，每行只拆排一次。本服务用 **FastAPI + SQLite**
核算「改完余下各行最少要预借的字粒总数」，给出各类借量、改行顺序，并支持师傅
随时登记实借、按实做顺序报完工，报工核对通过才改账。

## 业务规则落地

| 规矩 | 实现 |
| --- | --- |
| 排字盘只容一行，待改行只拆排一次 | 每行处理时先整行拆回原排，再排改稿；核算与报工都按行串行 |
| 未改文的行不动 | 原排/改稿序列完全相同 → 状态 `untouched`，不进核算，报工拒收 |
| 每步可用散字 + 本行拆回，借字可周转 | 借字即入散字台账，后续各行可继续使用 |
| 最少预借 + 改行顺序 | 精确 DFS（节点携带库存与借量向量 + 同掩码支配剪枝），待改行 ≤10，求全局最优 |
| 记实借 / 报工与核算可同时进行 | 写事务 `BEGIN IMMEDIATE` + 锁重试；核算在同一快照读散字与待改行 |
| 同一台账版本 | 单据带单调 `version`，每次记借/报工 +1；核算结果标注取用的版本号 |
| 够排整行才更新 | 报工在同一写锁内核对「散字 + 本行拆回 ≥ 改稿需求」，不足则拒收、不改账 |
| 重复报完工不增减 | 已 `done` 的行重复报工（版本相符或未带版本）按原格式幂等返回，版本与字数不变 |
| 拒收不改账 | 拒收只留 `report_reject` 事件（记当时判断所据的版本），散字、行状态、版本均不变 |

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/orders` | 开单：≤10 行、每行 ≤30 粒，填原排/改稿编号序列与各类散字数 |
| GET | `/orders/{id}` | 查单：版本、行状态、散字台账、累计实借 |
| POST | `/orders/{id}/borrow` | 登记本次实借各类字数（入散字，版本 +1） |
| POST | `/orders/{id}/report` | 报完工；可带 `expected_version` 乐观锁，不符返 409 |
| GET | `/orders/{id}/plan` | 最少预借核算，结果带 `version` 与逐步借量/库存 |
| GET | `/orders/{id}/events` | 台账事件流水（含拒收原因） |
| GET | `/healthz` | 健康检查 |

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档
#   http://localhost:8000/docs
# SQLite 数据持久化在命名卷 huozi-data（库文件 /data/huozi.db）
```

在 `/docs` 里依次试：

1. `POST /orders` 开单（示例见下）；
2. `GET /orders/{id}/plan` 看最少借量、各类借量、改行顺序与版本号；
3. `POST /orders/{id}/borrow` 按计划登记实借；
4. `POST /orders/{id}/report` 按返回的 `order` 顺序逐行报完工；
5. 不够字时先报工会收到 422 拒收（台账不变），借足后再报。

开单示例：

```json
{
  "title": "样张",
  "lines": [
    {"original": ["天", "地"], "revised": ["天", "地"]},
    {"original": ["天"], "revised": ["地"]},
    {"original": ["地"], "revised": ["人"]}
  ],
  "loose": {"天": 1}
}
```

## 本地开发与自测（无 Docker 时）

```bash
python3 -m venv --without-pip .venv          # 系统缺 ensurepip 时
.venv/bin/python get-pip.py                  # 引导 pip（如有 pip 可跳过）
.venv/bin/pip install -r requirements.txt pytest httpx
HUOZI_DB=/tmp/dev.db .venv/bin/uvicorn app.main:app --reload
.venv/bin/python -m pytest tests/ -q
```

## 目录

```
app/planner.py   纯算法：单顺序模拟 + 精确优化 DFS + 暴力枚举（测试对照）
app/db.py        SQLite 台账、WAL、写事务重试、事件流水
app/service.py   开单/记借/报工核对/核算编排
app/schemas.py   Pydantic 入参出参与限额校验
app/main.py      FastAPI 路由与错误码
tests/           算法随机对照（500 例级）+ API 关键自测
```

## 关键设计说明

- **核算为什么是精确最优**：固定改行顺序下过程确定，最优顺序是排列问题；
  DFS 在每个掩码上只保留「不被支配」的借量向量（旧向量逐分量 ≤ 新向量时，
  新状态未来可行空间是子集，可安全丢弃），配合贪心初解上界，10 行规模亚秒级返回。
- **版本与一致性**：核算用只读事务在同一快照取版本、散字、待改行；写操作走
  `BEGIN IMMEDIATE`，并发下靠锁重试串行化，事件流水保证每次改动可追溯。
- **报工单事务**：核对（乐观锁、行状态、整行缺口）与落账在同一把 `BEGIN IMMEDIATE`
  写锁内完成，两行争最后一粒字时只有一行能通过，另一行按最新散字拒收；
  拒收流水在同事务提交后才抛出，散字、行状态、版本均不变。
- **回执同快照**：报工/查单的版本与整本散字账在同一只读快照内读出，
  WAL 下不阻塞别的单登记实借。
