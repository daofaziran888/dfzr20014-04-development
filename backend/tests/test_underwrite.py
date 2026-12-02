"""承保发车判定 / 承保放行回执 场景测试。

完整复现任务情境：
- 调度排定上午十点发车，司机实际换乙车（沪B20002），旧保单（仅保甲车沪A10001）
  时间区间仍有效；
- 承保人更正保单生效范围，自十点起覆盖乙车，更正版本先处于待签发（写入延迟）；
- 十点用乙车发起确认：延迟窗口内不得提前承保/放行；
- 完成保单签发后重查调度：新回执按 v2 保单放行；
- 调度只凭已放行回执完成下发，并把保单版本、车辆、发车时间交给运单；
- 回执重试幂等、不重复计保费；后来补签的 v3 不能改写已发车凭证；
- 保额不足不得标成已承保；甲车保单不能用于乙车；待办理车次保留原因。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
import unittest

from app.seed import SEED_ROWS
from app.store import _txn_ctx, store

DEP_TEN = "2026-12-02 10:00"
CARGO = 600000.0
RATE = "2.0"
PREMIUM = 1200.0
PLATE_A = "沪A10001"  # 甲车（旧保单承保车辆）
PLATE_B = "沪B20002"  # 乙车（司机实际驾驶）
CARRIER = "顺达物流"


class UnderwriteScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test-underwrite.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute(
                "CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        import app.services.insurance as ins_mod

        self.ins_mod = ins_mod
        self._old_commit_hook = ins_mod.POLICY_COMMIT_HOOK
        self._old_write_delay = ins_mod.POLICY_WRITE_DELAY
        ins_mod.POLICY_COMMIT_HOOK = None
        ins_mod.POLICY_WRITE_DELAY = None

    def tearDown(self):
        self.ins_mod.POLICY_COMMIT_HOOK = self._old_commit_hook
        self.ins_mod.POLICY_WRITE_DELAY = self._old_write_delay
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 场景装配 ──

    def build_trip(self, *, cargo: float = CARGO, limit: float | None = None,
                    a_plate: str = PLATE_A, b_plate: str = PLATE_B,
                    departure: str = DEP_TEN, carrier: str = CARRIER,
                    issue_old: bool = True):
        from app.services.shipment import ShipmentService
        from app.services.insurance import InsuranceService
        from app.services.dispatch import DispatchService

        shipment, missing = ShipmentService().create_entry({
            "货物品名": "精密设备", "起运地": "上海", "目的地": "成都",
            "要求到达日期": "2026-12-20",
        })
        self.assertEqual(missing, [])

        ins_svc = InsuranceService()
        old_policy, missing = ins_svc.create_entry({
            "运单号": str(shipment["id"]),
            "货值金额": cargo,
            "保额": cargo if limit is None else limit,
            "保费费率": RATE,
            "生效开始": "2026-12-01 00:00",
            "生效结束": "2026-12-31 23:59",
            "承保车辆": a_plate,
            "承保承运商": carrier,
            "负责人": "承保员",
            "备注说明": "旧保单仅承保甲车，十点时段仍在生效区间内",
        })
        self.assertEqual(missing, [])
        if issue_old:
            issued, err = ins_svc.issue_policy(old_policy["id"], now=datetime(2026, 12, 1, 9, 0))
            self.assertIsNone(err)
            old_policy = issued

        disp_svc = DispatchService()
        dispatch, missing = disp_svc.create_entry({
            "承运商": carrier,
            "分配运单": str(shipment["id"]),
            "车辆编号": a_plate,
            "发车时间": departure,
            "负责人": "调度员",
            "备注说明": "排定上午十点发车，计划甲车",
        })
        self.assertEqual(missing, [])
        return {
            "shipment": shipment,
            "ins_svc": ins_svc,
            "disp_svc": disp_svc,
            "old_policy": old_policy,
            "dispatch": dispatch,
        }

    def receipts_for(self, dispatch_id):
        return [r for r in store.rows("underwrite")
                if str(r.get("调度单号")) == str(dispatch_id)]

    def waybills_for(self, dispatch_id):
        return [w for w in store.rows("waybill")
                if str(w.get("调度单号")) == str(dispatch_id)]

    # ── 三要素规则 ──

    def test_value_above_insured_limit_never_released(self):
        from app.services.underwrite import UnderwriteService

        ctx = self.build_trip(cargo=600000.0, limit=300000.0)
        # 让旧保单直接覆盖乙车，但保额只有货值一半。
        ctx["ins_svc"].correct_policy(ctx["old_policy"]["id"], {
            "承保车辆": PLATE_B,
        })
        # 更正版本未签发；直接再签发一个足额？这里改为构造一张已签发的不足额保单：
        weak, _ = ctx["ins_svc"].create_entry({
            "运单号": str(ctx["shipment"]["id"]),
            "货值金额": 600000.0, "保额": 300000.0, "保费费率": "2.0",
            "生效开始": "2026-12-01 00:00", "生效结束": "2026-12-31 23:59",
            "承保车辆": PLATE_B, "承保承运商": CARRIER,
        })
        ctx["ins_svc"].run_action(weak["id"], "确认投保")

        receipt = UnderwriteService().decide(
            ctx["dispatch"]["id"], vehicle=PLATE_B, departure_time=DEP_TEN,
            idempotency_key="value-limit-case",
        )
        self.assertEqual(receipt["承保结果"], "待办理")
        self.assertIn("保额", receipt["待办理原因"])
        amount_checks = [
            c for ev in receipt["核验明细"]
            for c in ev["核验项"] if c["项"] == "货值保额"
        ]
        self.assertTrue(any(not c["通过"] for c in amount_checks))
        self.assertFalse(any(r["承保结果"] == "已放行" for r in self.receipts_for(ctx["dispatch"]["id"])))
        # 调度不得被判定步骤放行。
        self.assertEqual(store.find("dispatch", ctx["dispatch"]["id"])["status"], "草稿")
        self.assertEqual(self.waybills_for(ctx["dispatch"]["id"]), [])

    def test_interval_boundary_inclusive(self):
        from app.services.underwrite import UnderwriteService, parse_moment

        ctx = self.build_trip()
        uw = UnderwriteService()
        policy = ctx["old_policy"]
        # 直接构造区间核验：十点整为起点、十二点整为终点，均含端点。
        for moment_text, expected in [
            ("2026-12-02 09:59", False),
            ("2026-12-02 10:00", True),
            ("2026-12-02 12:00", True),
            ("2026-12-02 12:01", False),
        ]:
            policy["生效开始"] = "2026-12-02 10:00"
            policy["生效结束"] = "2026-12-02 12:00"
            policy["承保车辆"] = PLATE_B
            ev = uw.evaluate_policy(
                policy, when=parse_moment(moment_text), vehicle=PLATE_B,
                cargo_value=CARGO, carrier=CARRIER,
            )
            interval = next(c for c in ev["核验项"] if c["项"] == "保单生效区间")
            self.assertEqual(interval["通过"], expected, moment_text)

    def test_vehicle_scope_a_policy_cannot_cover_b(self):
        from app.services.underwrite import UnderwriteService, parse_moment

        ctx = self.build_trip()
        uw = UnderwriteService()
        when = parse_moment(DEP_TEN)
        ev_a = uw.evaluate_policy(
            ctx["old_policy"], when=when, vehicle=PLATE_A, cargo_value=CARGO, carrier=CARRIER)
        ev_b = uw.evaluate_policy(
            ctx["old_policy"], when=when, vehicle=PLATE_B, cargo_value=CARGO, carrier=CARRIER)
        self.assertTrue(ev_a["通过"])
        self.assertFalse(ev_b["通过"])
        self.assertIn("车辆归属", ev_b["未通过项"])
        vehicle_check = next(c for c in ev_b["核验项"] if c["项"] == "车辆归属")
        self.assertFalse(vehicle_check["通过"])
        self.assertIn("乙车", vehicle_check["明细"])

    # ── 主叙事：十点乙车 + 更正延迟 + 签发 + 重查 + 放行交接 ──

    def test_ten_am_switch_to_b_correction_reissue_and_handoff(self):
        from app.services.underwrite import UnderwriteService

        ctx = self.build_trip()
        uw = UnderwriteService()
        ins = ctx["ins_svc"]
        disp_svc = ctx["disp_svc"]
        dispatch_id = ctx["dispatch"]["id"]
        old_no = ctx["old_policy"]["保单号"]

        # ① 十点用乙车发起确认：旧保单时间有效但只保甲车 → 待办理，不得提前承保。
        r1 = uw.decide(
            dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN,
            idempotency_key="narrative-attempt-1",
        )
        self.assertEqual(r1["承保结果"], "待办理")
        self.assertEqual(r1["实际车辆"], PLATE_B)
        self.assertIn("车辆归属", r1["待办理原因"])
        self.assertEqual(store.find("dispatch", dispatch_id)["status"], "草稿")
        self.assertEqual(self.waybills_for(dispatch_id), [])

        # ② 承保人更正保单生效范围：同一保单号生成 v2，自十点起覆盖乙车；
        #    更正版本提交后仍是「待确认」，即保单写入/签发尚未完成的在途状态。
        v2, err = ins.correct_policy(ctx["old_policy"]["id"], {
            "承保车辆": f"{PLATE_A},{PLATE_B}",
            "生效开始": DEP_TEN,
            "生效结束": "2026-12-31 23:59",
            "更正说明": "承保人更正生效范围，从十点起覆盖乙车",
        })
        self.assertIsNone(err)
        self.assertEqual(v2["保单号"], old_no)
        self.assertEqual(v2["生效版本"], "v2")
        self.assertEqual(v2["版本序号"], 2)
        self.assertEqual(v2["更正自版本"], "v1")
        self.assertEqual(v2["status"], "待确认")

        # ③ 更正版本未签发时再次重查：仍不得放行（没有提前承保）。
        r_pending = uw.decide(
            dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN,
            idempotency_key="narrative-before-issue",
        )
        self.assertEqual(r_pending["承保结果"], "待办理")
        self.assertTrue(any(
            str(ev.get("保单记录ID")) == str(v2["id"]) and not ev["通过"]
            for ev in r_pending["核验明细"]
        ))
        self.assertEqual(
            [r for r in self.receipts_for(dispatch_id) if r["承保结果"] == "已放行"],
            [],
            "保单签发完成前不得出现已放行回执（提前承保）",
        )
        self.assertEqual(store.find("dispatch", dispatch_id)["status"], "草稿")

        # ④ 完成保单签发（写入完成），随后重查调度。
        issued_v2, err = ins.issue_policy(v2["id"], now=datetime(2026, 12, 2, 9, 59))
        self.assertIsNone(err)
        self.assertEqual(issued_v2["status"], "已确认")
        self.assertTrue(issued_v2["签发时间"])

        r2 = uw.decide(
            dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN,
            idempotency_key="narrative-final-v2",
        )
        self.assertEqual(r2["承保结果"], "已放行")
        self.assertEqual(r2["承保结论"], "承保放行")
        self.assertEqual(r2["保单号"], old_no)
        self.assertEqual(r2["保单版本"], "v2")
        self.assertEqual(r2["保单记录ID"], v2["id"])
        self.assertEqual(r2["实际车辆"], PLATE_B)
        self.assertEqual(r2["实际发车时间"], DEP_TEN)
        self.assertEqual(r2["保额"], CARGO)
        self.assertEqual(r2["货值金额"], CARGO)
        self.assertEqual(r2["保费"], PREMIUM)
        self.assertEqual(r2["保费计收"], 1)
        receipt_no = r2["回执编号"]

        # ⑤ 回执重试：同幂等键 / 重试接口均返回同一回执，不新增、不重复计保费。
        replay = uw.decide(
            dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN,
            idempotency_key="narrative-final-v2",
        )
        self.assertEqual(replay["id"], r2["id"])
        retried = uw.retry_receipt(receipt_no)
        self.assertEqual(retried["id"], r2["id"])
        self.assertEqual(retried["重试次数"], 1)
        uw.retry_receipt(receipt_no)
        self.assertEqual(store.find("underwrite", r2["id"])["重试次数"], 2)

        trip_receipts = self.receipts_for(dispatch_id)
        self.assertEqual(len(trip_receipts), 3)  # r1、签发前重查、最终放行
        self.assertEqual(len({r["id"] for r in trip_receipts}), 3)
        self.assertEqual(uw.premium_charged_total(dispatch_id), PREMIUM)
        versions = ins.versions_of(old_no)
        self.assertEqual([v["生效版本"] for v in versions], ["v1", "v2"])
        # 种子保单 3 条之外，本车次只新增 v1、v2 两个版本行；重试不产生新保单。
        self.assertEqual(len([r for r in store.rows("insurance") if r["保单号"] == old_no]), 2)
        self.assertEqual(len(store.rows("insurance")), 5)

        # ⑥ 调度凭承保放行回执完成下发：这是唯一负责放行下发的步骤。
        dispatch_after, msg = disp_svc.release_with_receipt(dispatch_id, receipt_no)
        self.assertIsNotNone(dispatch_after, msg)
        self.assertEqual(dispatch_after["status"], "已确认")
        self.assertEqual(dispatch_after["承保回执号"], receipt_no)
        self.assertEqual(dispatch_after["保单号"], old_no)
        self.assertEqual(dispatch_after["保单版本"], "v2")
        self.assertEqual(dispatch_after["车辆编号"], PLATE_B)  # 实际车辆回写调度
        self.assertEqual(dispatch_after["原车辆编号"], PLATE_A)
        self.assertEqual(dispatch_after["实际发车时间"], DEP_TEN)
        self.assertIn(receipt_no, msg)

        # ⑦ 保单版本、车辆与发车时间交给运单。
        wbs = self.waybills_for(dispatch_id)
        self.assertEqual(len(wbs), 1)
        wb = wbs[0]
        self.assertEqual(wb["保单版本"], "v2")
        self.assertEqual(wb["保单号"], old_no)
        self.assertEqual(wb["保单记录ID"], v2["id"])
        self.assertEqual(wb["车辆编号"], PLATE_B)
        self.assertEqual(wb["发车时间"], DEP_TEN)
        self.assertEqual(wb["承保回执号"], receipt_no)

        # ⑧ 下发重试幂等：同一回执重复下发不重复生成运单。
        again, msg2 = disp_svc.release_with_receipt(dispatch_id, receipt_no)
        self.assertIsNotNone(again)
        self.assertEqual(len(self.waybills_for(dispatch_id)), 1)
        again2, _ = disp_svc.release_with_receipt(dispatch_id)  # 不传回执 → 沿用绑定
        self.assertEqual(len(self.waybills_for(dispatch_id)), 1)

        # ⑨ 后来补签 v3 不能改写已发车凭证：重查仍返回冻结的 v2 回执与运单快照。
        v3, err = ins.correct_policy(v2["id"], {
            "承保车辆": PLATE_B,
            "生效开始": "2026-12-02 10:00",
            "生效结束": "2026-12-05 23:59",
            "更正说明": "发车后补签的新版本",
        })
        self.assertIsNone(err)
        ins.issue_policy(v3["id"])
        frozen = uw.decide(dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN)
        self.assertEqual(frozen["id"], r2["id"])
        self.assertEqual(frozen["保单记录ID"], v2["id"])
        self.assertEqual(frozen["保单版本"], "v2")
        frozen_row = store.find("underwrite", r2["id"])
        self.assertEqual(frozen_row["保单记录ID"], v2["id"])
        wb_after = self.waybills_for(dispatch_id)[0]
        self.assertEqual(wb_after["保单版本"], "v2")

        # ⑩ 车次状态重查接口：可追溯实际采用版本与下发状态。
        status = uw.trip_status(dispatch_id)
        self.assertEqual(status["有效放行回执"]["id"], r2["id"])
        self.assertTrue(status["已凭回执下发"])
        self.assertEqual(status["调度状态"], "已确认")

    def test_pending_receipt_cannot_release_dispatch(self):
        from app.services.underwrite import UnderwriteService

        ctx = self.build_trip()
        uw = UnderwriteService()
        pending = uw.decide(ctx["dispatch"]["id"], vehicle=PLATE_B, departure_time=DEP_TEN,
                            idempotency_key="pending-only")
        self.assertEqual(pending["承保结果"], "待办理")
        dispatch, msg = ctx["disp_svc"].release_with_receipt(
            ctx["dispatch"]["id"], pending["回执编号"])
        self.assertIsNone(dispatch)
        self.assertIn("待办理", msg)
        self.assertEqual(store.find("dispatch", ctx["dispatch"]["id"])["status"], "草稿")
        self.assertEqual(self.waybills_for(ctx["dispatch"]["id"]), [])

    def test_generic_action_release_uses_latest_receipt(self):
        """通用动作入口 POST /api/dispatch/{id}/actions「承保放行下发」同样可用。"""
        from app.services.underwrite import UnderwriteService

        ctx = self.build_trip()
        uw = UnderwriteService()
        receipt = uw.decide(ctx["dispatch"]["id"], vehicle=PLATE_A, departure_time=DEP_TEN,
                            idempotency_key="generic-action")
        self.assertEqual(receipt["承保结果"], "已放行")
        entry, message = ctx["disp_svc"].run_action(ctx["dispatch"]["id"], "承保放行下发")
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")
        self.assertEqual(entry["承保回执号"], receipt["回执编号"])
        wbs = self.waybills_for(ctx["dispatch"]["id"])
        self.assertEqual(len(wbs), 1)
        self.assertEqual(wbs[0]["保单版本"], receipt["保单版本"])

    # ── 写入延迟并发窗口 ──

    def test_delayed_policy_write_does_not_cause_early_release(self):
        """十点发起乙车确认时保单签发写入被延迟；窗口内判定只见旧甲车保单。"""
        from app.services.underwrite import UnderwriteService

        ctx = self.build_trip()
        uw = UnderwriteService()
        ins = ctx["ins_svc"]
        dispatch_id = ctx["dispatch"]["id"]

        # 更正版本已生成但尚未签发；把「签发写入」阻塞在事务之前的延迟钩子上。
        v2, err = ins.correct_policy(ctx["old_policy"]["id"], {
            "承保车辆": f"{PLATE_A},{PLATE_B}",
            "生效开始": DEP_TEN,
            "生效结束": "2026-12-31 23:59",
        })
        self.assertIsNone(err)

        entered = threading.Event()
        allow_write = threading.Event()

        def delayed_write(policy_ref):
            entered.set()
            self.assertTrue(allow_write.wait(timeout=10), "延迟钩子等待超时")

        self.ins_mod.POLICY_WRITE_DELAY = delayed_write

        result_box: dict = {}

        def issue_in_thread():
            result_box["issued"], result_box["error"] = ins.issue_policy(v2["id"])

        thread = threading.Thread(target=issue_in_thread, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(timeout=5), "未进入保单写入延迟钩子")

        # 延迟窗口内发起十点乙车确认：新保单尚未写入/签发，只能看到旧甲车保单。
        mid = uw.decide(dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN,
                        idempotency_key="during-delayed-write")
        self.assertEqual(mid["承保结果"], "待办理")
        self.assertEqual(
            [r for r in self.receipts_for(dispatch_id) if r["承保结果"] == "已放行"],
            [],
        )

        # 完成保单写入（签发提交），随后重查 → 放行。
        allow_write.set()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(result_box.get("error"))
        self.assertEqual(result_box["issued"]["status"], "已确认")

        after = uw.decide(dispatch_id, vehicle=PLATE_B, departure_time=DEP_TEN,
                          idempotency_key="after-write-completed")
        self.assertEqual(after["承保结果"], "已放行")
        self.assertEqual(after["保单记录ID"], v2["id"])
        self.assertEqual(after["保单版本"], "v2")

    # ── HTTP 契约（路由层直接调用，无需 httpx） ──

    def test_router_endpoints_end_to_end(self):
        from app.underwrite_feature import decide, release_by_receipt, correct_policy, issue_policy
        from app.services.underwrite import UnderwriteService

        ctx = self.build_trip()
        dispatch_id = ctx["dispatch"]["id"]

        resp = decide({"调度单号": str(dispatch_id), "车辆编号": PLATE_B,
                       "发车时间": DEP_TEN, "幂等键": "http-1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["entry"]["承保结果"], "待办理")

        corrected = correct_policy(str(ctx["old_policy"]["id"]), {
            "承保车辆": f"{PLATE_A},{PLATE_B}", "生效开始": DEP_TEN,
            "生效结束": "2026-12-31 23:59",
        })
        v2_id = corrected["entry"]["id"]
        # 未签发：HTTP 重查仍待办理。
        resp2 = decide({"调度单号": dispatch_id, "实际车辆": PLATE_B,
                        "实际发车时间": DEP_TEN, "幂等键": "http-2"})
        self.assertFalse(resp2["ok"])

        issued = issue_policy(str(v2_id))
        self.assertTrue(issued["ok"])
        resp3 = decide({"调度单号": dispatch_id, "车辆": PLATE_B,
                        "发车时刻": DEP_TEN, "幂等键": "http-3"})
        self.assertTrue(resp3["ok"], resp3.get("message"))
        receipt_no = resp3["receipt"]["回执编号"]

        released = release_by_receipt({"调度单号": dispatch_id, "回执编号": receipt_no})
        self.assertTrue(released["ok"], released.get("message"))
        self.assertEqual(released["entry"]["status"], "已确认")

        # 回执查询与重试路由函数。
        from app.underwrite_feature import get_receipt, retry_receipt, trip_status
        got = get_receipt(receipt_no)
        self.assertEqual(got["id"], resp3["receipt"]["id"])
        retried = retry_receipt(receipt_no)
        self.assertEqual(retried["entry"]["id"], resp3["receipt"]["id"])
        status = trip_status(str(dispatch_id))
        self.assertEqual(status["有效放行回执"]["回执编号"], receipt_no)


if __name__ == "__main__":
    unittest.main()
