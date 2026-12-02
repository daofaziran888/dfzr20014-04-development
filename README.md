# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 承保发车判定（承保放行回执）

货物投保在保费计算之外，新增发车时刻的保单覆盖核验入口。判定以**实际发车时刻**和**实际车辆号牌**为准，同时核验三项条件，全部通过才生成「已放行」承保放行回执：

1. **货值/保额**：保单保额不得小于实际货值，保额不足一律为「待办理」，不得标成已承保；
2. **保单生效区间**：实际发车时刻落在 `生效开始 ~ 生效结束`（`YYYY-MM-DD HH:MM`，含端点，“从十点起覆盖”含十点整）；
3. **车辆归属**：实际车辆必须在保单 `承保车辆` 号牌范围内（顿号/逗号分隔，自动归一化），甲车保单不能用于乙车核验。

保单更正按同一 `保单号` 生成新版本（`生效版本` v1→v2…，`版本序号`、`更正自ID` 可追溯）；更正版本为「待确认」，经 `POST /api/insurance/{id}/issue`（或通用动作 `签发保单`/`确认投保`）签发后才参与核验。判定只读取已签发版本，写入延迟/未签发窗口内不会提前承保。

```sh
# 十点用实际乙车发起判定（兼容中文/英文字段名与幂等键）
curl -X POST http://127.0.0.1:8000/api/underwrite/decide \
  -H 'Content-Type: application/json' \
  -d '{"调度单号":"2","车辆编号":"沪B67890","发车时间":"2026-10-15 10:00","幂等键":"trip2-1000-b"}'

# 承保人更正保单范围：同保单号生成 v2，从十点起覆盖乙车
curl -X POST http://127.0.0.1:8000/api/insurance/1/correct \
  -H 'Content-Type: application/json' \
  -d '{"承保车辆":"沪A12345,沪B67890","生效开始":"2026-10-15 10:00","生效结束":"2026-10-31 23:59"}'
curl -X POST http://127.0.0.1:8000/api/insurance/4/issue

# 签发后重查 → 已放行回执（冻结保单号/版本/记录ID/车辆/时刻/保费快照）
curl -X POST http://127.0.0.1:8000/api/underwrite/decide \
  -H 'Content-Type: application/json' \
  -d '{"调度单号":"2","车辆":"沪B67890","发车时刻":"2026-10-15 10:00","幂等键":"trip2-1000-b-v2"}'

# 调度凭回执完成下发（唯一放行下发步骤），保单版本/车辆/发车时间交接给运单
curl -X POST http://127.0.0.1:8000/api/dispatch/2/release \
  -H 'Content-Type: application/json' \
  -d '{"回执编号":"UW-00000003"}'

curl http://127.0.0.1:8000/api/underwrite/trip/2      # 重查车次：调度状态、全部回执、有效放行
curl http://127.0.0.1:8000/api/underwrite/receipts   # 回执列表（可按 调度单号/承保结果/幂等键 过滤）
curl -X POST http://127.0.0.1:8000/api/underwrite/receipts/UW-00000003/retry
```

关键不变量：

- 同一幂等键/回执重试返回同一回执，不新增回执、不重复计保费；
- 车次一旦取得「已放行」回执即冻结保单版本快照，之后补签的新版本不能改写已发车凭证与运单；
- 只有凭「已放行」回执调用下发（`/api/dispatch/{id}/release` 或调度动作 `承保放行下发`）才会把调度置为已确认并生成带保单快照的运单；`decide` 本身不改调度、不生成运单；
- 未通过的车次保留 `待办理` 回执与逐条 `待办理原因`（保额不足/区间不符/车辆不在承保范围/保单未签发等），调度保持待办理。

端到端情境脚本（含“保单写入延迟”窗口与 22 项核查）：

```sh
cd backend && .venv/bin/python scripts/underwrite_scenario_http.py http://127.0.0.1:8000
```

领域规则与十点换车叙事的确定性测试见 `backend/tests/test_underwrite.py`（`make test` 共 47 项）。通用资源接口 `/api/underwrite` 同样可用（模块 key `underwrite`，别名 `underwriting`、`departure`）。
