# 还券召回决策 API（单标的，离线）

FastAPI + SQLite 的单标的还券召回试算服务。交易员录入现券股数、还券期限与
借出批次后，服务给出**费用最低的新增召回清单**（整批召回），并可在发函后
持续试算。无解时列出全部批次都已发函情况下各到期日的最坏缺口。

## 快速启动

```bash
docker compose up --build
# API:      http://127.0.0.1:8000
# Swagger:  http://127.0.0.1:8000/docs
# 健康检查:  http://127.0.0.1:8000/health
```

数据保存在命名卷 `recall-data` 的 `/data/recall.db`。

本地不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

### 一键演示

服务启动后执行合成请求演示（发函、改预计日、到账、结清前后试算）：

```bash
sh demo/demo.sh
# 自定义地址：BASE=http://127.0.0.1:8000 sh demo/demo.sh
```

## 业务规则

- 单标的：一本账。`on_hand_shares` 是现券底数；可用股数 =
  现券底数 + 已确认到账批次 − 已结清还券。
- 录入上限：还券记录 **至多 12 笔**，借出批次 **至多 18 批**；超出返回 409。
  股数必须为正整数，整批召回费必须为**非负整数**。
- 预计到券日**当日**即计入试算（`expected_arrival <= due_date`）。
- 稳健性：对**任一借券方**，假设其全部未到账批次同时落空，各到期日的
  累计可用券仍须覆盖累计还券需求。同一时点只考虑一个借券方整体落空；
  基准为可用券，发函/已发函批次按预计到账日贡献。
- 未发函（`pending`）批次在试算中不贡献股票；选中即视为发出新召回函并
  计入整批召回费。已发函（`recalled`）批次贡献股票但**不再计费**。已到账
  （`arrived`）批次已在可用股数中，不重复计入。
- 费用相同者优先选择**批次更少**的方案，再按批次 ID 升序字典序决定。
  无法在任何到期日前到账的新批次不会入选（只增费用）。
- 无解时返回 `feasible=false`，`no_solution.dates` 给出“所有剩余批次都
  发函”下每个到期日的：全到账累计、最坏到券累计、最坏缺口 `gap`、
  全到账缺口 `all_batches_gap`，以及 `worst_gap_total`。
- 已发函批次**不可撤回**：重复对已发函批次调用发函接口是幂等的空操作，
  不会重复计费。
- 发函后可修改预计到账日；已到账批次不可再改。
- 整批到账每批**只入账一次**：重复确认返回 200 但不会二次加股。
- 还券只能动用已到账股票：可用券足够时整笔结清并扣减；不足时返回 409，
  账面与还券状态均不变。同一笔还券不能重复结清。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/state` | 账面、还券记录、借出批次全量视图 |
| PUT | `/api/book` | 建立/更正现券账簿并重算可用股数 |
| POST | `/api/obligations` | 新增还券记录（期限、股数），最多 12 笔 |
| POST | `/api/batches` | 新增借出批次（借券方、股数、预计到账日、整批召回费），最多 18 批 |
| GET | `/api/plan` | 按最新账面求最低费用新增召回清单；无解返回最坏缺口 |
| POST | `/api/recalls` | 发出召回函（提交批次 ID，幂等） |
| PATCH | `/api/batches/{id}/expected-arrival` | 发函后修改预计到账日 |
| POST | `/api/batches/{id}/arrive` | 确认整批到账（仅一次入账） |
| POST | `/api/obligations/{id}/settle` | 足额时整笔结清还券 |

`GET /api/plan` 主要字段：

```json
{
  "feasible": true,
  "current_available_shares": 900,
  "open_requirement_shares": 1500,
  "new_recalls": [1, 2, 4, 5, 6],
  "new_recall_letters": [{"batch_id": 1, "borrower": "中信证券", "shares": 300,
                           "expected_arrival": "2027-01-03", "recall_fee": 400}],
  "new_recall_shares": 1150,
  "new_fee_total": 1330,
  "already_recalled": [],
  "projection": [
    {"due_date": "2027-01-05", "required_cumulative": 300,
     "all_batches_available_cumulative": 1200,
     "worst_case_available_cumulative": 900,
     "worst_case_failed_borrower": "中信证券", "buffer": 600}
  ],
  "no_solution": null
}
```

`projection` 中的 `all_batches_available_cumulative` 是该方案下（含已发函
批次与新增批次）全部按期到账的累计值；`worst_case_available_cumulative`
是再叠加“某一借券方整体落空”后的最坏累计值，`buffer` 为最坏值与需求的差。

## 测试

```bash
python3 -m pytest -q
```

- `tests/test_planner.py`：费用最优、到账日边界、单借券方整体落空、
  同费平局、无解缺口等纯逻辑用例。
- `tests/test_api.py`：上限、校验、发函幂等、改期、到账只记一次、
  券不足账面不变、重复结清拒绝等端到端用例。

规划器另用穷举子集做过随机交叉校验（见提交说明中的实测记录）。

## 目录

```
app/
  main.py      FastAPI 路由与业务编排
  planner.py   纯函数规划器（费用最优 + 最坏情形）
  db.py        SQLite 模式、事务与账本重算
  schemas.py   Pydantic 请求/响应模型
tests/         单元与 API 集成测试
demo/demo.sh   合成请求一键演示
```
