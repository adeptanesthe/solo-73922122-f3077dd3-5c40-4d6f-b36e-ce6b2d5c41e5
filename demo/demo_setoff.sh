#!/usr/bin/env sh
# Synthetic end-to-end demo for bilateral set-off (抵销):
# partial offset -> recall trial on remainders -> physical settlement.
# Requires the service at $BASE (default http://127.0.0.1:8000) and curl.
# Start from an empty book (fresh recall-data volume) for deterministic IDs:
#   docker compose down -v && docker compose up --build
set -u

BASE="${BASE:-http://127.0.0.1:8000}"

say() { printf '\n=== %s ===\n' "$1"; }
post() { curl -sS -w '\n[HTTP %{http_code}]\n' -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
put() { curl -sS -w '\n[HTTP %{http_code}]\n' -X PUT "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
get() { curl -sS -w '\n[HTTP %{http_code}]\n' "$BASE$1"; echo; }

say "1. 录入现券：600519，现券底数 100 股"
put /api/book '{"symbol":"600519","on_hand_shares":100}'

say "2. 录入借出批次：对手方=中信证券，批次 100 股，预计 2027-03-03 到账"
post /api/batches '{"borrower":"中信证券","shares":100,"expected_arrival":"2027-03-03","recall_fee":200}'

say "3. 录入还券单：出借方=中信证券，待还 80 股，到期 2027-03-10（登记出借方）"
post /api/obligations '{"due_date":"2027-03-10","shares":80,"lender":"中信证券"}'

say "4. 对批次 1 发出召回函（已发函未到账，才具备抵销资格）"
post /api/recalls '{"batch_ids":[1]}'

say "5. 试算（抵销前）：还券需求 80 股，批次 1 全额 100 股在途"
get /api/plan

say "6. 办理部分抵销：回单 SO-2027-0001，抵销 30 股（双方余量均足够）"
post /api/set-offs '{"receipt_no":"SO-2027-0001","batch_id":1,"obligation_id":1,"offset_shares":30}'

say "7. 原样重报同一回单：幂等返回同一笔（HTTP 200），不二次扣减"
post /api/set-offs '{"receipt_no":"SO-2027-0001","batch_id":1,"obligation_id":1,"offset_shares":30}'

say "8. 改报同号回单但更换股数：拒绝（HTTP 409），账面保留"
post /api/set-offs '{"receipt_no":"SO-2027-0001","batch_id":1,"obligation_id":1,"offset_shares":35}'

say "9. 试算（抵销后）：召回只计未交收余量——需求 50、批次余量 70"
get /api/plan

say "10. 批次 1 实物到账：只按剩余 70 股入账（可用券 100+70=170）"
post /api/batches/1/arrive '{}'

say "11. 实物交收报错股数（49）：拒绝；改报余量 50 股才过账"
post /api/obligations/1/settle '{"shares":49}'
post /api/obligations/1/settle '{"shares":50}'

say "12. 全量账面：原始股数留档，余量、抵销记录与可用券 120 股"
get /api/state
