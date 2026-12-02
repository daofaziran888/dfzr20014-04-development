"""调度指令领域服务：货源匹配后下发调度，action完成后自动生成电子运单。

承保发车判定上线后，调度可凭 ``承保放行回执`` 完成下发：回执须为「已放行」、
归属本车次且冻结保单版本；下发后把保单号、保单版本、实际车辆与实际发车时间
随调度快照交给电子运单。回执驱动的下发幂等：同一回执重复下发不重复生成运单。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


# 通用动作入口可识别的“凭回执下发”动作名
RECEIPT_RELEASE_ACTIONS = {
    "承保放行下发", "凭回执下发", "回执放行", "承保放行", "发车放行",
}


class DispatchService(BaseModuleService):
    MODULE = "dispatch"
    ENTITY = "调度单"
    OPERATION_TERM = "下发调度"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "承运商", "分配运单", "车辆编号", "发车时间",
        "实际车辆编号", "实际发车时间", "承保回执号", "保单号", "保单版本",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["承运商", "分配运单", "车辆编号", "发车时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"下发调度": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str):
        """拦截凭回执下发类动作：该动作必须携带（或自动选取）承保放行回执。"""
        if action.strip() in RECEIPT_RELEASE_ACTIONS:
            return self.release_with_receipt(entry_id)
        return super().run_action(entry_id, action)

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "下发调度" and entry.get("status") == "已确认":
            self._generate_waybill_and_tracking(entry)

    # ── 承保放行回执驱动的下发 ──

    def _resolve_dispatch_row(self, dispatch_ref: Any) -> dict[str, Any] | None:
        text = str(dispatch_ref or "").strip()
        rows = store.rows(self.MODULE)
        if text.isdigit():
            hit = next((r for r in rows if int(r.get("id", -1)) == int(text)), None)
            if hit:
                return hit
        return next(
            (r for r in rows if str(r.get("登记编号", "")) == text or str(r.get("id", "")) == text),
            None,
        )

    def _resolve_receipt_row(self, receipt_ref: Any, dispatch: dict[str, Any]) -> dict[str, Any] | None:
        rows = store.rows("underwrite")
        if receipt_ref in (None, ""):
            # 未显式指定回执时，取本车次最新一张已放行回执。
            released = [
                r for r in rows
                if str(r.get("调度单号")) == str(dispatch.get("id"))
                and r.get("承保结果") == "已放行"
            ]
            return max(released, key=lambda r: int(r.get("id", 0)), default=None)
        text = str(receipt_ref).strip()
        if text.isdigit():
            hit = next((r for r in rows if int(r.get("id", -1)) == int(text)), None)
            if hit:
                return hit
        return next(
            (
                r for r in rows
                if str(r.get("回执编号", "")) == text
                or str(r.get("回执号", "")) == text
                or str(r.get("登记编号", "")) == text
            ),
            None,
        )

    def release_with_receipt(
        self,
        dispatch_ref: Any,
        receipt_ref: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """凭承保放行回执完成调度下发。

        返回 ``(调度单, 消息)``；校验失败时调度单为 None。幂等重复调用（同一回执）
        返回原调度单且不重复生成运单；已下发车次不能改用其他回执。
        """
        with store.edit(self.MODULE):
            dispatch = self._resolve_dispatch_row(dispatch_ref)
            if dispatch is None:
                return None, f"调度单 {dispatch_ref} 不存在"

            # 已下发车次：只允许沿用已绑定的回执，重试幂等，不重复生成运单。
            if dispatch.get("status") == "已确认" and dispatch.get("承保回执号"):
                bound_no = str(dispatch.get("承保回执号"))
                bound_receipt = self._resolve_receipt_row(bound_no, dispatch)
                bound_id = str((bound_receipt or {}).get("id", ""))
                ref_text = "" if receipt_ref in (None, "") else str(receipt_ref).strip()
                if ref_text == "" or ref_text == bound_no or ref_text == bound_id:
                    return dispatch, (
                        f"调度单已凭回执 {bound_no} 下发（保单 {dispatch.get('保单号')} "
                        f"{dispatch.get('保单版本')}），重试保持原凭证，不重复生成运单/计保费"
                    )
                return None, (
                    f"调度单已凭回执 {bound_no} 下发并冻结保单版本，"
                    "后来补签的保单或其他回执不能改写已发车凭证"
                )

            receipt = self._resolve_receipt_row(receipt_ref, dispatch)
            if receipt is None:
                return None, "未找到承保放行回执，请先发起承保发车判定并取得「已放行」回执"
            if receipt.get("承保结果") != "已放行":
                reason = receipt.get("待办理原因") or "承保核验未通过"
                return None, f"回执 {receipt.get('回执编号')} 尚为「待办理」，不能用于下发：{reason}"
            if str(receipt.get("调度单号")) != str(dispatch.get("id")) and \
                    str(receipt.get("车次编号")) != str(dispatch.get("登记编号", "")):
                return None, (
                    f"回执 {receipt.get('回执编号')} 属于车次 {receipt.get('车次编号') or receipt.get('调度单号')}，"
                    f"不能用于调度单 {dispatch.get('登记编号') or dispatch.get('id')}"
                )
            if receipt.get("已用于下发") and str(receipt.get("下发调度ID") or "") not in {"", str(dispatch.get("id"))}:
                return None, f"回执 {receipt.get('回执编号')} 已用于其他调度单下发"

            now_text = datetime.now().strftime("%Y-%m-%d %H:%M")
            actual_vehicle = receipt.get("实际车辆") or receipt.get("实际车辆编号") or dispatch.get("车辆编号")
            actual_departure = receipt.get("实际发车时间") or dispatch.get("发车时间")

            dispatch["status"] = "已确认"
            dispatch["pending"] = False
            dispatch["abnormal"] = False
            dispatch["承保回执号"] = receipt.get("回执编号")
            dispatch["保单号"] = receipt.get("保单号", "")
            dispatch["保单版本"] = receipt.get("保单版本", "")
            dispatch["保单记录ID"] = receipt.get("保单记录ID")
            dispatch["原车辆编号"] = dispatch.get("车辆编号", "")
            dispatch["车辆编号"] = actual_vehicle
            dispatch["实际车辆编号"] = actual_vehicle
            dispatch["计划发车时间"] = dispatch.get("发车时间", "")
            dispatch["发车时间"] = actual_departure
            dispatch["实际发车时间"] = actual_departure
            dispatch["放行时间"] = receipt.get("放行时间") or now_text

            receipt["已用于下发"] = True
            receipt["下发时间"] = now_text
            receipt["下发调度ID"] = str(dispatch.get("id"))

        # 事务提交后生成电子运单并交接保单快照（与既有跨模块副作用一致）。
        waybill = self._generate_waybill_and_tracking(dispatch, receipt)
        msg = (
            f"调度单已凭承保放行回执 {receipt.get('回执编号')} 下发："
            f"保单 {receipt.get('保单号')} {receipt.get('保单版本')}，"
            f"车辆 {actual_vehicle}，实际发车 {actual_departure}；"
            f"运单 {waybill.get('登记编号') if waybill else ''} 已生成并交接保单版本/车辆/发车时间"
        )
        return dispatch, msg

    def _generate_waybill_and_tracking(
        self,
        dispatch_entry: dict[str, Any],
        receipt: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        departure = dispatch_entry.get("发车时间", datetime.now().strftime("%Y-%m-%d %H:%M"))
        try:
            dep_dt = datetime.strptime(str(departure), "%Y-%m-%d %H:%M")
        except ValueError:
            dep_dt = datetime.now()
        eta = dep_dt + timedelta(hours=48)

        actual_vehicle = (
            (receipt or {}).get("实际车辆")
            or dispatch_entry.get("实际车辆编号")
            or dispatch_entry.get("车辆编号", "")
        )
        policy_version = (receipt or {}).get("保单版本") or dispatch_entry.get("保单版本", "v1")

        with store.edit("waybill"):
            wb_rows = store.rows("waybill")
            wb_id = max((int(r.get("id", 0)) for r in wb_rows), default=0) + 1
            waybill = {
                "id": wb_id,
                "调度单号": str(dispatch_entry.get("id", "")),
                "车辆编号": actual_vehicle,
                "发车时间": departure,
                "实际装车时间": departure,
                "预计到达": eta.strftime("%Y-%m-%d %H:%M"),
                "签收状态": "未签收",
                "承保回执号": (receipt or {}).get("回执编号") or dispatch_entry.get("承保回执号", ""),
                "保单号": (receipt or {}).get("保单号") or dispatch_entry.get("保单号", ""),
                "保单版本": policy_version,
                "保单记录ID": (receipt or {}).get("保单记录ID") or dispatch_entry.get("保单记录ID"),
                "承保结果": (receipt or {}).get("承保结果", ""),
                "登记编号": f"WAYB-{wb_id:04d}",
                "负责人": dispatch_entry.get("负责人", ""),
                "生效版本": policy_version or "v1",
                "备注说明": (
                    f"调度单{dispatch_entry.get('id')}自动生成"
                    + (
                        f"；承保放行回执{(receipt or {}).get('回执编号')}，"
                        f"保单{(receipt or {}).get('保单号')} {policy_version}，"
                        f"车辆{actual_vehicle}，发车{departure}"
                        if receipt is not None
                        else ""
                    )
                ),
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            wb_rows.append(waybill)
            return waybill
