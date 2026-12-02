"""承保发车判定领域服务：发车时刻核验保单覆盖范围并生成承保放行回执。

判定三要素（全部通过才放行）：
1. 货值/保额：保单保额不小于本次实际货值，保额不足不得标成已承保；
2. 保单生效区间：以**实际发车时刻**（而非排期时刻或保单签发时刻）落在
   ``[生效开始, 生效结束]`` 内，边界含端点（“从十点起覆盖”含十点整）；
3. 车辆归属：**实际车辆号牌**必须在保单 ``承保车辆`` 范围内，甲车保单不得用于乙车。

回执与追溯规则：
- 每次判定生成一条回执记录；未通过时为 ``待办理`` 并保留逐条原因；
- 同一调度车次一旦生成 ``已放行`` 回执即冻结保单版本快照，重试返回同一回执，
  不新增回执、不重复计保费；后来补签/更正的保单版本不能改写已发车凭证；
- 调度凭 ``已放行`` 回执调用 DispatchService 完成下发，并把保单版本、实际车辆、
  实际发车时间交给电子运单。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class UnderwriteError(ValueError):
    """承保判定请求无法处理（如调度单不存在）。"""


# 请求字段别名：服务方法与 HTTP 入口都容忍中文/英文/历史命名。
DISPATCH_KEYS = ("调度单号", "调度单ID", "调度id", "dispatch_id", "dispatch_ref", "车次")
VEHICLE_KEYS = ("车辆编号", "实际车辆", "实际车辆编号", "车辆", "vehicle", "plate")
DEPARTURE_KEYS = ("发车时间", "实际发车时间", "实际发车时刻", "发车时刻", "departure_time", "depart_at")
CARGO_KEYS = ("货值金额", "货物价值", "货值", "cargo_value", "declared_value")
IDEM_KEYS = ("幂等键", "幂等号", "请求编号", "请求ID", "idempotency_key", "request_id", "client_token")
POLICY_ID_KEYS = ("保单记录ID", "保单版本ID", "policy_id", "insurance_id")
POLICY_NO_KEYS = ("保单号", "policy_no")
ACTOR_KEYS = ("负责人", "办理人", "操作人", "actor", "operator")


def pick(payload: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None and str(payload[key]).strip() != "":
            return payload[key]
    return default


def parse_moment(value: Any) -> datetime | None:
    """解析 ``YYYY-MM-DD HH:MM[:SS]`` / 日期 / ISO 时间。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def normalize_plate(plate: Any) -> str:
    """号牌归一：去空白、大写，便于跨写法匹配。"""
    return "".join(str(plate or "").split()).upper()


def parse_plate_scope(value: Any) -> list[str]:
    """把保单承保车辆字段解析为归一化号牌列表，支持列表或分隔字符串。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        text = str(value)
        for sep in ("、", "，", ",", ";", "；", "|", "/", "\n", " "):
            text = text.replace(sep, ",")
        raw_items = text.split(",")
    plates: list[str] = []
    for item in raw_items:
        plate = normalize_plate(item)
        if plate and plate not in plates:
            plates.append(plate)
    return plates


def to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


class UnderwriteService(BaseModuleService):
    MODULE = "underwrite"
    ENTITY = "承保放行回执"
    OPERATION_TERM = "承保发车判定"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "回执编号", "调度单号", "车次编号", "实际车辆", "实际发车时间",
        "货值金额", "保额", "保单号", "保单版本", "保单记录ID",
        "承保结果", "待办理原因", "幂等键", "放行时间",
        "负责人", "登记编号", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["调度单号"]
    STATUS_ORDER = ["待办理", "已放行", "已撤销"]
    ACTION_RULES = {"撤销回执": "已撤销"}
    NEGATIVE_ACTIONS = ["撤销回执"]

    # ── 定位 ──

    def resolve_dispatch(self, ref: Any) -> dict[str, Any] | None:
        """按调度单 id、登记编号（DISP-xxxx）或行内调度单号定位。"""
        if ref is None or str(ref).strip() == "":
            return None
        text = str(ref).strip()
        rows = store.rows("dispatch")
        if text.isdigit():
            hit = next((r for r in rows if int(r.get("id", -1)) == int(text)), None)
            if hit:
                return hit
        return next(
            (r for r in rows if str(r.get("登记编号", "")) == text or str(r.get("id", "")) == text),
            None,
        )

    def resolve_receipt(self, ref: Any) -> dict[str, Any] | None:
        """按回执行 id、回执编号（UW-xxxxxxxx）或登记编号定位。"""
        if ref is None or str(ref).strip() == "":
            return None
        text = str(ref).strip()
        rows = store.rows(self.MODULE)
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

    def trip_policy_refs(self, dispatch: dict[str, Any]) -> set[str]:
        """收集与调度车次关联的运单引用：分配运单、本调度生成的运单及其编号。"""
        refs = {
            str(dispatch.get("分配运单") or "").strip(),
            str(dispatch.get("登记编号") or "").strip(),
            str(dispatch.get("id") or "").strip(),
        }
        for wb in store.rows("waybill"):
            if str(wb.get("调度单号") or "").strip() in {
                str(dispatch.get("id") or ""),
                str(dispatch.get("登记编号") or ""),
            }:
                refs.add(str(wb.get("id") or "").strip())
                refs.add(str(wb.get("登记编号") or "").strip())
        return {ref for ref in refs if ref}

    def find_policy_versions(
        self,
        dispatch: dict[str, Any],
        *,
        policy_id: Any = None,
        policy_no: Any = None,
    ) -> list[dict[str, Any]]:
        """返回车次关联的全部保单版本行（含未签发版本，供诊断）。"""
        insurance_rows = store.rows("insurance")
        if policy_id is not None and str(policy_id).strip():
            return [r for r in insurance_rows if str(r.get("id")) == str(policy_id).strip()]
        if policy_no:
            return [r for r in insurance_rows if str(r.get("保单号")) == str(policy_no).strip()]
        refs = self.trip_policy_refs(dispatch)
        return [
            r for r in insurance_rows
            if str(r.get("运单号") or "").strip() in refs
            or str(r.get("调度单号") or "").strip() == str(dispatch.get("id") or "")
        ]

    # ── 三要素核验 ──

    def evaluate_policy(
        self,
        policy: dict[str, Any],
        *,
        when: datetime,
        vehicle: str,
        cargo_value: float | None = None,
        carrier: str | None = None,
    ) -> dict[str, Any]:
        """对单个保单版本执行货值、区间、车辆三项核验，返回逐项明细。"""
        checks: list[dict[str, Any]] = []

        issued = policy.get("status") == "已确认"
        checks.append({
            "项": "保单签发",
            "通过": issued,
            "明细": f"保单版本状态为「{policy.get('status')}」，仅已签发保单可用于放行",
        })

        policy_cargo = to_float(policy.get("货值金额"), 0.0)
        cargo = cargo_value if cargo_value is not None else policy_cargo
        limit_raw = policy.get("保额")
        limit = to_float(limit_raw, policy_cargo) if limit_raw not in (None, "") else policy_cargo
        amount_ok = cargo > 0 and limit + 1e-9 >= cargo
        checks.append({
            "项": "货值保额",
            "通过": amount_ok,
            "货值金额": round(cargo, 2),
            "保额": round(limit, 2),
            "明细": (
                f"货值 {cargo:.2f} 元，保额 {limit:.2f} 元，"
                + ("保额足额覆盖货值" if amount_ok else "保额不足以覆盖货值，不得标记已承保")
            ),
        })

        start = parse_moment(policy.get("生效开始"))
        end = parse_moment(policy.get("生效结束"))
        if start is None or end is None:
            interval_ok = False
            interval_detail = "保单未登记完整生效区间（生效开始/生效结束）"
        else:
            interval_ok = start <= when <= end
            interval_detail = (
                f"保单区间 {policy.get('生效开始')} 至 {policy.get('生效结束')}；"
                f"实际发车时刻 {when.strftime('%Y-%m-%d %H:%M')}，"
                + ("在区间内（含端点）" if interval_ok else "不在生效区间内")
            )
        checks.append({"项": "保单生效区间", "通过": interval_ok, "明细": interval_detail})

        plates = parse_plate_scope(policy.get("承保车辆"))
        actual_plate = normalize_plate(vehicle)
        vehicle_ok = bool(actual_plate) and actual_plate in plates
        carrier_note = ""
        if carrier and policy.get("承保承运商"):
            carrier_note = f"；保单承保承运商「{policy.get('承保承运商')}」，调度承运商「{carrier}」"
        checks.append({
            "项": "车辆归属",
            "通过": vehicle_ok,
            "实际车辆": vehicle,
            "承保车辆": policy.get("承保车辆", ""),
            "明细": (
                f"实际车辆 {vehicle or '（未提供）'}，保单承保车辆 {policy.get('承保车辆') or '（未登记）'}"
                + ("，车辆归属匹配" if vehicle_ok else "，实际车辆不在保单承保范围内，甲车保单不得用于乙车核验")
                + carrier_note
            ),
        })

        passed = all(bool(c["通过"]) for c in checks)
        return {
            "保单记录ID": policy.get("id"),
            "保单号": policy.get("保单号"),
            "保单版本": policy.get("生效版本", "v1"),
            "保单状态": policy.get("status"),
            "通过": passed,
            "保额": round(limit, 2),
            "货值金额": round(cargo, 2),
            "保费": policy.get("保费"),
            "保费费率": policy.get("保费费率"),
            "核验项": checks,
            "未通过项": [c["项"] for c in checks if not c["通过"]],
        }

    # ── 判定与回执 ──

    def decide_from_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.decide(
            dispatch_ref=pick(payload, DISPATCH_KEYS),
            vehicle=pick(payload, VEHICLE_KEYS),
            departure_time=pick(payload, DEPARTURE_KEYS),
            cargo_value=pick(payload, CARGO_KEYS),
            idempotency_key=pick(payload, IDEM_KEYS),
            policy_id=pick(payload, POLICY_ID_KEYS),
            policy_no=pick(payload, POLICY_NO_KEYS),
            actor=pick(payload, ACTOR_KEYS),
        )

    def decide(
        self,
        dispatch_ref: Any,
        *,
        vehicle: Any = None,
        departure_time: Any = None,
        cargo_value: Any = None,
        idempotency_key: Any = None,
        policy_id: Any = None,
        policy_no: Any = None,
        actor: Any = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """执行承保发车判定并落库回执；同一幂等键/已放行车次重试返回冻结回执。"""
        dispatch = self.resolve_dispatch(dispatch_ref)
        if dispatch is None:
            raise UnderwriteError(f"调度单 {dispatch_ref} 不存在，无法发起承保发车判定")

        actual_vehicle = str(vehicle or dispatch.get("车辆编号") or "").strip()
        time_text = departure_time if departure_time not in (None, "") else dispatch.get("发车时间")
        when = parse_moment(time_text)
        if when is None:
            raise UnderwriteError(f"发车时间无法识别：{time_text!r}，请使用 YYYY-MM-DD HH:MM")
        cargo_override = to_float(cargo_value) if cargo_value not in (None, "") else None
        idem_key = str(idempotency_key).strip() if idempotency_key not in (None, "") else ""
        operator = str(actor or dispatch.get("负责人") or "调度").strip()
        moment_text = when.strftime("%Y-%m-%d %H:%M")

        with store.edit(self.MODULE):
            receipts = store.rows(self.MODULE)

            # 1) 显式幂等键：同一请求重试直接返回原回执，不新增、不计费。
            if idem_key:
                duplicate = next((r for r in receipts if str(r.get("幂等键") or "") == idem_key), None)
                if duplicate is not None:
                    duplicate["重试次数"] = int(duplicate.get("重试次数") or 0) + 0
                    duplicate["最近重试时间"] = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
                    return duplicate

            # 2) 车次已有已放行回执：凭证冻结，后续重查/补签均不改写。
            frozen = next(
                (
                    r for r in receipts
                    if str(r.get("调度单号")) == str(dispatch.get("id"))
                    and r.get("承保结果") == "已放行"
                ),
                None,
            )
            if frozen is not None:
                frozen["最近重查时间"] = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
                return frozen

            # 3) 对全部关联保单版本做三要素核验。
            policies = self.find_policy_versions(dispatch, policy_id=policy_id, policy_no=policy_no)
            evaluations = [
                self.evaluate_policy(
                    p,
                    when=when,
                    vehicle=actual_vehicle,
                    cargo_value=cargo_override,
                    carrier=str(dispatch.get("承运商") or ""),
                )
                for p in policies
            ]
            passing = [e for e in evaluations if e["通过"]]
            passing.sort(key=lambda e: (int(e.get("保单记录ID") or 0), str(e.get("保单版本"))), reverse=True)

            rid = max((int(r.get("id", 0)) for r in receipts), default=0) + 1
            receipt_no = f"UW-{rid:08d}"
            base = {
                "id": rid,
                "回执编号": receipt_no,
                "回执号": receipt_no,
                "登记编号": f"UWRC-{rid:0004}",
                "调度单号": str(dispatch.get("id")),
                "车次编号": dispatch.get("登记编号", ""),
                "承运商": dispatch.get("承运商", ""),
                "计划车辆": dispatch.get("车辆编号", ""),
                "计划发车时间": dispatch.get("发车时间", ""),
                "实际车辆": actual_vehicle,
                "实际车辆编号": actual_vehicle,
                "实际发车时间": moment_text,
                "幂等键": idem_key,
                "负责人": operator,
                "生效版本": "v1",
                "重试次数": 0,
                "已用于下发": False,
                "核验明细": evaluations,
            }

            if passing:
                chosen = passing[0]
                policy_row = next(
                    p for p in policies if str(p.get("id")) == str(chosen["保单记录ID"])
                )
                premium = chosen.get("保费")
                if premium in (None, ""):
                    try:
                        rate = float(policy_row.get("保费费率") or 0)
                        premium = round(chosen["货值金额"] * rate / 1000.0, 2)
                    except (ValueError, TypeError):
                        premium = 0.0
                receipt = {
                    **base,
                    "货值金额": chosen["货值金额"],
                    "保额": chosen["保额"],
                    "保单号": chosen["保单号"],
                    "保单版本": chosen["保单版本"],
                    "保单记录ID": chosen["保单记录ID"],
                    "保费": premium,
                    "保费费率": chosen.get("保费费率", ""),
                    "保费计收": 1,
                    "承保结果": "已放行",
                    "承保结论": "承保放行",
                    "待办理原因": "",
                    "放行时间": (now or datetime.now()).strftime("%Y-%m-%d %H:%M"),
                    "status": "已放行",
                    "pending": False,
                    "abnormal": False,
                    "备注说明": (
                        f"按实际发车时刻 {moment_text}、实际车辆 {actual_vehicle} 核验通过，"
                        f"采用保单 {chosen['保单号']} {chosen['保单版本']}（记录ID {chosen['保单记录ID']}）"
                    ),
                }
            else:
                # 选择最接近通过的版本（未通过项最少，其次最新）作为原因载体。
                def failure_rank(e: dict[str, Any]) -> tuple[int, int]:
                    return (len(e.get("未通过项", [])), -int(e.get("保单记录ID") or 0))

                ranked = sorted(evaluations, key=failure_rank) if evaluations else []
                reasons: list[str] = []
                if not policies:
                    reasons.append("车次未关联任何保单记录，需先投保并签发保单")
                for ev in ranked:
                    failed = [f"[{c['项']}] {c['明细']}" for c in ev["核验项"] if not c["通过"]]
                    label = f"保单 {ev.get('保单号')} {ev.get('保单版本')}（状态 {ev.get('保单状态')}）"
                    reasons.append(f"{label}：" + "；".join(failed))
                reason_text = " | ".join(reasons) if reasons else "承保核验未通过"
                receipt = {
                    **base,
                    "货值金额": cargo_override if cargo_override is not None else (
                        to_float(dispatch.get("货值金额"), 0.0) or None
                    ),
                    "保额": None,
                    "保单号": "",
                    "保单版本": "",
                    "保单记录ID": None,
                    "保费": 0.0,
                    "保费计收": 0,
                    "承保结果": "待办理",
                    "承保结论": "待办理",
                    "待办理原因": reason_text,
                    "放行时间": "",
                    "status": "待办理",
                    "pending": True,
                    "abnormal": False,
                    "备注说明": f"承保发车判定未通过，保留待办理原因：{reason_text}",
                }

            receipts.append(receipt)
            return receipt

    def retry_receipt(self, receipt_ref: Any) -> dict[str, Any]:
        """回执重试：返回原回执，仅记录重试痕迹，不新增回执、不重复计保费。"""
        with store.edit(self.MODULE):
            receipt = self.resolve_receipt(receipt_ref)
            if receipt is None:
                raise UnderwriteError(f"承保放行回执 {receipt_ref} 不存在")
            receipt["重试次数"] = int(receipt.get("重试次数") or 0) + 1
            receipt["最近重试时间"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return receipt

    def trip_status(self, dispatch_ref: Any) -> dict[str, Any]:
        """重查调度车次的承保状态：调度单 + 全部回执（按时间）+ 最新回执。"""
        dispatch = self.resolve_dispatch(dispatch_ref)
        if dispatch is None:
            raise UnderwriteError(f"调度单 {dispatch_ref} 不存在")
        receipts = [
            r for r in store.rows(self.MODULE)
            if str(r.get("调度单号")) == str(dispatch.get("id"))
        ]
        receipts.sort(key=lambda r: int(r.get("id", 0)))
        latest = receipts[-1] if receipts else None
        released = next((r for r in reversed(receipts) if r.get("承保结果") == "已放行"), None)
        return {
            "调度单": dispatch,
            "调度状态": dispatch.get("status"),
            "车次编号": dispatch.get("登记编号"),
            "回执列表": receipts,
            "最新回执": latest,
            "有效放行回执": released,
            "已凭回执下发": bool(dispatch.get("承保回执号")),
        }

    def premium_charged_total(self, dispatch_ref: Any) -> float:
        """该车次已计收保费合计（重试不增加）。"""
        dispatch = self.resolve_dispatch(dispatch_ref)
        if dispatch is None:
            return 0.0
        total = 0.0
        for r in store.rows(self.MODULE):
            if str(r.get("调度单号")) == str(dispatch.get("id")) and r.get("承保结果") == "已放行":
                total += to_float(r.get("保费"), 0.0)
        return round(total, 2)
