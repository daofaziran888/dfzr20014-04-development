#!/usr/bin/env python3
"""承保发车判定端到端场景（HTTP）：十点乙车、保单写入延迟、签发重查、回执放行。

用法：
  1. 启动服务（使用全新库）：
     WORKBENCH_DB=/tmp/uw-demo/wb.sqlite3 DISPATCH_DB=/tmp/uw-demo/dq.sqlite3 \
       .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8011
  2. 运行：
     .venv/bin/python scripts/underwrite_scenario_http.py http://127.0.0.1:8011

脚本基于种子数据：调度单 2 排定 2026-10-15 10:00（沪B67890 乙车），
保单 INS-00000001（v1）仅承保甲车沪A12345，且生效区间覆盖十点。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"

DISPATCH_ID = "2"
DEPARTURE = "2026-10-15 10:00"
PLATE_A = "沪A12345"
PLATE_B = "沪B67890"
POLICY_ID = "1"

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8")
        print(f"  HTTP {exc.code} {path}: {payload}")
        raise


def wait_health() -> None:
    for _ in range(50):
        try:
            call("GET", "/api/health")
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("服务未就绪")


def main() -> int:
    wait_health()
    print(f"== 承保发车判定场景 @ {BASE} ==")

    disp = call("GET", f"/api/dispatch/{DISPATCH_ID}")
    print(f"调度单 {disp['id']} {disp.get('登记编号')}：排定发车 {disp.get('发车时间')}，"
          f"计划车辆 {disp.get('车辆编号')}，状态 {disp.get('status')}")
    check("调度排定上午十点", disp.get("发车时间") == DEPARTURE, disp.get("发车时间", ""))

    # ① 十点用乙车发起确认：旧保单（v1，仅保甲车）时间仍有效 → 待办理。
    r1 = call("POST", "/api/underwrite/decide", {
        "调度单号": DISPATCH_ID, "车辆编号": PLATE_B, "发车时间": DEPARTURE,
        "幂等键": "demo-10am-b-attempt-1",
    })
    rc1 = r1["entry"]
    print(f"① 首次判定：{rc1['承保结果']} 回执 {rc1['回执编号']}")
    print(f"   原因：{rc1['待办理原因'][:160]}")
    check("乙车首次判定不放行", rc1["承保结果"] == "待办理")
    check("原因指向车辆归属", "车辆归属" in rc1["待办理原因"])
    d_after_1 = call("GET", f"/api/dispatch/{DISPATCH_ID}")
    check("判定步骤不改动调度状态", d_after_1.get("status") == "待确认", d_after_1.get("status", ""))

    # ② 承保人更正保单生效范围：同保单号生成 v2，从十点起覆盖乙车（此时尚未签发=写入延迟窗口）。
    corr = call("POST", f"/api/insurance/{POLICY_ID}/correct", {
        "承保车辆": f"{PLATE_A},{PLATE_B}",
        "生效开始": DEPARTURE,
        "生效结束": "2026-10-31 23:59",
        "更正说明": "承保人更正保单生效范围，从十点起覆盖乙车",
    })
    v2 = corr["entry"]
    print(f"② 保单更正：{v2['保单号']} 新版本 {v2['生效版本']}（记录ID {v2['id']}），状态 {v2['status']}")
    check("更正生成同保单号 v2", v2["保单号"] == "INS-00000001" and v2["生效版本"] == "v2")
    check("更正版本待签发（写入未完成）", v2["status"] == "待确认")

    # ③ 保单写入延迟窗口内重查：v2 未签发，仍不得提前承保。
    r2 = call("POST", "/api/underwrite/decide", {
        "调度单号": DISPATCH_ID, "实际车辆": PLATE_B, "实际发车时间": DEPARTURE,
        "幂等键": "demo-before-issue",
    })
    rc2 = r2["entry"]
    print(f"③ 延迟窗口重查：{rc2['承保结果']}（不得出现已放行）")
    check("写入延迟期间无提前承保", rc2["承保结果"] == "待办理")
    released_before = call("GET", "/api/underwrite/receipts")
    released_items = [r for r in released_before["items"] if r.get("承保结果") == "已放行"]
    check("库中无已放行回执", len(released_items) == 0, f"total={len(released_items)}")

    # ④ 完成保单签发，随后重查调度。
    issued = call("POST", f"/api/insurance/{v2['id']}/issue")
    print(f"④ 保单签发完成：{issued['entry']['保单号']} {issued['entry']['生效版本']}，"
          f"签发时间 {issued['entry'].get('签发时间')}")
    check("v2 已签发", issued["entry"]["status"] == "已确认")

    r3 = call("POST", "/api/underwrite/decide", {
        "调度单号": DISPATCH_ID, "车辆": PLATE_B, "发车时刻": DEPARTURE,
        "幂等键": "demo-final-v2",
    })
    rc3 = r3["receipt"]
    print(f"⑤ 签发后重查：{rc3['承保结果']} 回执 {rc3['回执编号']}，"
          f"采用 {rc3['保单号']} {rc3['保单版本']}（记录ID {rc3['保单记录ID']}），保费 {rc3['保费']}")
    check("签发后乙车十点判定放行", rc3["承保结果"] == "已放行")
    check("采用实际更正版本 v2", str(rc3["保单记录ID"]) == str(v2["id"]) and rc3["保单版本"] == "v2")
    check("快照实际车辆与时刻", rc3["实际车辆"] == PLATE_B and rc3["实际发车时间"] == DEPARTURE)

    # ⑤b 回执重试：同幂等键返回同一回执；重试接口不新增、不重复计保费。
    replay = call("POST", "/api/underwrite/decide", {
        "调度单号": DISPATCH_ID, "车辆": PLATE_B, "发车时刻": DEPARTURE,
        "幂等键": "demo-final-v2",
    })
    check("同幂等键重试返回同一回执", replay["entry"]["id"] == rc3["id"])
    retry = call("POST", f"/api/underwrite/receipts/{rc3['回执编号']}/retry", {})
    check("回执重试接口返回同一回执", retry["entry"]["id"] == rc3["id"]
          and retry["entry"]["重试次数"] >= 1)
    receipts = call("GET", "/api/underwrite/receipts")
    trip_receipts = [r for r in receipts["items"] if str(r.get("调度单号")) == DISPATCH_ID]
    premium_sum = sum(float(r.get("保费") or 0) for r in trip_receipts if r.get("承保结果") == "已放行")
    check("车次仅一张放行回执且保费只计一次",
          len([r for r in trip_receipts if r["承保结果"] == "已放行"]) == 1
          and abs(premium_sum - float(rc3["保费"])) < 1e-6, f"premium_sum={premium_sum}")

    # ⑥ 调度凭承保放行回执完成下发（唯一放行下发步骤）。
    rel = call("POST", f"/api/dispatch/{DISPATCH_ID}/release", {"回执编号": rc3["回执编号"]})
    d = rel["entry"]
    print(f"⑥ 调度凭回执下发：状态 {d['status']}，回执 {d.get('承保回执号')}，"
          f"保单 {d.get('保单号')} {d.get('保单版本')}，车辆 {d.get('车辆编号')}")
    check("调度下发为已确认", d["status"] == "已确认")
    check("调度交接保单版本/车辆/时间",
          d.get("保单版本") == "v2" and d.get("车辆编号") == PLATE_B
          and d.get("实际发车时间") == DEPARTURE)

    # ⑦ 运单收到保单版本、车辆与发车时间。
    wbs = call("GET", "/api/waybill?size=200")["items"]
    handed = [w for w in wbs if w.get("承保回执号") == rc3["回执编号"]]
    check("运单交接回执快照", len(handed) == 1)
    if handed:
        wb = handed[0]
        print(f"⑦ 运单 {wb.get('登记编号')}：保单版本 {wb.get('保单版本')}，"
              f"车辆 {wb.get('车辆编号')}，发车 {wb.get('发车时间')}")
        check("运单字段完整", wb.get("保单版本") == "v2" and wb.get("车辆编号") == PLATE_B
              and wb.get("发车时间") == DEPARTURE)

    # ⑧ 后来补签 v3 不能改写已发车凭证；重复下发幂等。
    v3 = call("POST", f"/api/insurance/{v2['id']}/correct", {
        "承保车辆": PLATE_B, "生效开始": DEPARTURE, "生效结束": "2026-10-20 23:59",
        "更正说明": "发车后补签版本",
    })["entry"]
    call("POST", f"/api/insurance/{v3['id']}/issue")
    again = call("POST", "/api/underwrite/decide", {
        "调度单号": DISPATCH_ID, "车辆": PLATE_B, "发车时刻": DEPARTURE,
    })
    check("补签后重查仍冻结原 v2 回执",
          again["entry"]["id"] == rc3["id"] and again["entry"]["保单版本"] == "v2")
    rel2 = call("POST", f"/api/dispatch/{DISPATCH_ID}/release", {"回执编号": rc3["回执编号"]})
    check("重复下发幂等", rel2["entry"]["status"] == "已确认")
    wbs2 = call("GET", "/api/waybill?size=200")["items"]
    check("重复下发未重复生成运单",
          len([w for w in wbs2 if w.get("承保回执号") == rc3["回执编号"]]) == 1)

    status = call("GET", f"/api/underwrite/trip/{DISPATCH_ID}")
    print(f"⑨ 车次重查：调度状态 {status['调度状态']}，回执数 {len(status['回执列表'])}，"
          f"有效放行 {status['有效放行回执']['回执编号']}，已凭回执下发={status['已凭回执下发']}")

    print("\n== 审计结论 ==")
    print("放行责任步骤：POST /api/dispatch/{id}/release（凭已放行回执）将调度置为已确认并生成运单；")
    print("           /api/underwrite/decide 只生成回执，不改动调度、不生成运单。")
    print("提前承保核查：保单 v2 未签发的延迟窗口内两次判定均为「待办理」，库中无已放行回执；")
    print("           仅在 v2 签发后的重查才产生 UW 放行回执，且冻结 v2 快照。")

    failed = [name for name, ok, _ in checks if not ok]
    print(f"\n共 {len(checks)} 项核查，失败 {len(failed)} 项。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
