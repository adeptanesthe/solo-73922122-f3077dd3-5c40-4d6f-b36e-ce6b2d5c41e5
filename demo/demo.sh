#!/usr/bin/env sh
# Synthetic end-to-end demo: plan -> send letters -> arrival -> settle.
# Requires the service at $BASE (default http://127.0.0.1:8000) and curl.
set -eu

BASE="${BASE:-http://127.0.0.1:8000}"

say() { printf '\n=== %s ===\n' "$1"; }
post() { curl -fsS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
put() { curl -fsS -X PUT "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
patch() { curl -fsS -X PATCH "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
get() { curl -fsS "$BASE$1"; echo; }

say "1. 录入现券：600519，现券 900 股"
put /api/book '{"symbol":"600519","on_hand_shares":900}'

say "2. 录入 4 笔还券期限（合计 1500 股）"
post /api/obligations '{"due_date":"2027-01-05","shares":300}'
post /api/obligations '{"due_date":"2027-01-15","shares":500}'
post /api/obligations '{"due_date":"2027-01-25","shares":400}'
post /api/obligations '{"due_date":"2027-02-05","shares":300}'

say "3. 录入 8 批借出股票（4 个借券方，整批召回费为整数）"
post /api/batches '{"borrower":"中信证券","shares":300,"expected_arrival":"2027-01-03","recall_fee":400}'
post /api/batches '{"borrower":"中信证券","shares":200,"expected_arrival":"2027-01-10","recall_fee":250}'
post /api/batches '{"borrower":"华泰证券","shares":400,"expected_arrival":"2027-01-12","recall_fee":700}'
post /api/batches '{"borrower":"华泰证券","shares":150,"expected_arrival":"2027-01-20","recall_fee":100}'
post /api/batches '{"borrower":"国泰君安","shares":350,"expected_arrival":"2027-01-18","recall_fee":500}'
post /api/batches '{"borrower":"国泰君安","shares":150,"expected_arrival":"2027-01-08","recall_fee":80}'
post /api/batches '{"borrower":"招商证券","shares":300,"expected_arrival":"2027-01-22","recall_fee":900}'
post /api/batches '{"borrower":"招商证券","shares":200,"expected_arrival":"2027-02-10","recall_fee":50}'

say "4. 发函前试算：最低费用新增召回清单"
get /api/plan

say "5. 发出召回函（批次 1、2、4、5、6）"
post /api/recalls '{"batch_ids":[1,2,4,5,6]}'

say "6. 发函后再试算：已发函批次免计新增费用"
get /api/plan

say "7. 修改批次 2 的预计到账日（发函后仍可改）"
patch /api/batches/2/expected-arrival '{"expected_arrival":"2027-01-04"}'

say "8. 整批到账：批次 1 到账 300 股，重复确认不会重复入账"
post /api/batches/1/arrive '{}'
post /api/batches/1/arrive '{}'

say "9. 还券：按未交收余量申报股数，足额才结清（第一笔 300 股）"
post /api/obligations/1/settle '{"shares":300}'

say "10. 账面与最新试算"
get /api/state
get /api/plan
