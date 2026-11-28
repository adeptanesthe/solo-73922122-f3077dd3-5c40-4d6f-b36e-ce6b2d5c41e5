# 还券召回决策 API（单标的，离线）

FastAPI + SQLite 的单标的还券召回试算服务。交易员录入现券股数、还券期限与
借出批次后，服务给出**费用最低的新增召回清单**（整批召回），并可在发函后
持续试算。无解时列出全部批次都已发函情况下各到期日的最坏缺口。同一对手方
既借券又等收券时，清算员还可凭双方确认的回单办理**双边抵销**，未抵销余量
继续走实物交收。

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

抵销专题演示（部分抵销 → 余量试算 → 实物交收，建议在空账上执行）：

```bash
sh demo/demo_setoff.sh
```

## 业务规则

- 单标的：一本账。`on_hand_shares` 是现券底数；可用股数 =
  现券底数 + 已确认到账批次的**实物余量** − 已结清还券的**实物余量**。
  抵销只轧两边账面、不动现券，因此始终不进这个口径；现券更正与服务重启
  重算时也按同一口径。
- 录入上限：还券记录 **至多 12 笔**，借出批次 **至多 18 批**；超出返回 409。
  股数必须为正整数，整批召回费必须为**非负整数**。
- 还券单可登记**出借方**（`lender`，可选）；只有登记了出借方的还券单才能
  参与抵销。还券单与借出批次都带 `offset_shares`（已抵销股数）与
  `remaining_shares`（未交收余量 = 原始股数 − 已抵销），原始股数永久留档。
- **双边抵销（`POST /api/set-offs`）**：提交双方确认的回单号、一笔
  已发函未到账的借出批次、一笔未结清还券单和正整数抵销股数。仅当
  借券方 = 出借方、且两边未交收余量都足够时，才在同一事务内同时扣减。
  - 回单号唯一。原样重报同一回单返回 HTTP 200 和同一笔存档，不二次扣减；
    同号回单改报批次、还券单或股数，返回 409 且账面不变。
  - 已到账批次、未发函批次、已结清还券单、未登记出借方的还券单均不可抵销；
    抵销股数超过任一边余量时拒绝（409），账面不变。
  - 抵销记录保存两边的原始股数，以及**入账后两笔余量**。
- 召回试算**只计未交收余量**：批次按 `原始股数 − 已抵销` 贡献，全部余量被
  抵销的批次与还券单直接退出试算；未抵销的记录沿用原请求继续交收。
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
- 整批到账每批**只入账一次**：重复确认返回 200 但不会二次加股。部分抵销的
  批次只按剩余实物余量贷记可用券；余量已全部抵销的批次无实物可到账，
  确认到账返回 409。
- 实物交收（`POST /api/obligations/{id}/settle`）**必须申报股数**：股数为
  正整数且**等于该还券单当前未交收余量**才可过账，并按该余量扣减可用券；
  已结清、股数不符或可用券不足一律 409，账面不变。同一笔还券不能重复结清。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/state` | 账面、还券记录、借出批次、抵销记录全量视图 |
| PUT | `/api/book` | 建立/更正现券账簿并重算可用股数 |
| POST | `/api/obligations` | 新增还券记录（期限、股数，可选出借方），最多 12 笔 |
| POST | `/api/batches` | 新增借出批次（借券方、股数、预计到账日、整批召回费），最多 18 批 |
| GET | `/api/plan` | 按最新账面求最低费用新增召回清单；无解返回最坏缺口 |
| POST | `/api/recalls` | 发出召回函（提交批次 ID，幂等） |
| PATCH | `/api/batches/{id}/expected-arrival` | 发函后修改预计到账日 |
| POST | `/api/batches/{id}/arrive` | 确认整批到账（仅一次入账，按实物余量贷记） |
| POST | `/api/set-offs` | 凭回单号办理双边抵销（同对手方、两边余量足够才扣减） |
| POST | `/api/obligations/{id}/settle` | 按申报股数办理实物交收（须等于未交收余量） |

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

### 抵销请求与响应

```json
// POST /api/set-offs
{
  "receipt_no": "SO-2027-0001",
  "batch_id": 1,
  "obligation_id": 1,
  "offset_shares": 30
}
```

```json
{
  "id": 1,
  "receipt_no": "SO-2027-0001",
  "batch_id": 1,
  "obligation_id": 1,
  "counterparty": "中信证券",
  "offset_shares": 30,
  "batch_original_shares": 100,
  "obligation_original_shares": 80,
  "batch_remaining_shares": 70,
  "obligation_remaining_shares": 50,
  "created_at": "2027-03-01T08:00:00+00:00"
}
```

实物交收改为必须带股数，例如
`POST /api/obligations/1/settle`，请求体 `{"shares": 50}`，其中 50 必须等于
该还券单当前的 `remaining_shares`。

## 测试

```bash
python3 -m pytest -q
```

- `tests/test_planner.py`：费用最优、到账日边界、单借券方整体落空、
  同费平局、无解缺口等纯逻辑用例。
- `tests/test_api.py`：上限、校验、发函幂等、改期、到账只记一次、
  券不足账面不变、重复结清拒绝、实物交收须报准确余量等端到端用例。
- `tests/test_setoff.py`：部分/全额抵销、回单幂等与同号改报拒绝、
  对手方与资格校验、余量不足拒绝、试算只计余量、部分抵销后到账与
  实物交收、现券更正/重启口径不变等端到端用例。

规划器另用穷举子集做过随机交叉校验（见提交说明中的实测记录）。

## 目录

```
app/
  main.py      FastAPI 路由与业务编排（含抵销与实物交收）
  planner.py   纯函数规划器（费用最优 + 最坏情形）
  db.py        SQLite 模式、迁移、事务与账本重算
  schemas.py   Pydantic 请求/响应模型
tests/         单元与 API 集成测试
demo/demo.sh       合成请求一键演示（召回全流程）
demo/demo_setoff.sh 合成请求一键演示（抵销、余量试算与实物交收）
```
